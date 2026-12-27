"""在进程内验证 W 检查后的真实请求与桌面停写窗口，不监听端口。"""

import shutil
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from dotclaw.awareness.schema import migrate_v11
from dotclaw.bootstrap.storage_lock import StorageInUseError, acquire_storage
from dotclaw.channel.web.app import create_app
from dotclaw.desktop.gateway import DESKTOP_ORIGIN, protect
from dotclaw.desktop.local import prepare_update, record_index_route, start_local
from dotclaw.desktop.profile import Connection, Profile, ProfileError
from dotclaw.operations import backup, restore
from dotclaw.operations.inventory import Installation, MaintenanceError, digest
from dotclaw.personal_tasks.calendar_schema import migrate_v12
from dotclaw.personal_tasks.repository import PersonalTaskStorageError
from dotclaw.personal_tasks.sqlite_repository import SqlitePersonalTaskRepository
from tests.operations.test_web import maintenance as maintenance

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def desktop(tmp_path):
    root = tmp_path / "桌面"
    root.mkdir()
    resources = tmp_path / "resources"
    shutil.copytree(ROOT / ".dotclaw/agentConfig", resources / "agents")
    template = resources / "config.example.yaml"
    shutil.copyfile(ROOT / "config.example.yaml", template)
    workspace = tmp_path / "外置工作目录"
    workspace.mkdir()
    (root / "workspace.txt").write_text(str(workspace), encoding="utf-8")
    (root / "profile.bin").write_bytes(b"synthetic-private-settings")
    profile = Profile.configure(Connection.model_validate_json(
        '{"mode":"local","endpoint":"http://127.0.0.1:1/v1","model":"offline"}'
    ), None)
    profile.settings.workspace = str(workspace)
    return profile, resources, Installation.read(template, desktop_root=root)


async def test_local_disabled_embedding_keeps_keyword_search_without_model_incident(desktop):
    profile, resources, install = desktop
    directory = install.root / "skills" / "knowledge"
    directory.mkdir(parents=True)
    (directory / "guide.md").write_text("alpha beta gamma", encoding="utf-8")
    host = await start_local(profile, install.root, resources, "1")
    try:
        assert host.llm_proxy.models_for_purpose("embedding") == ()
        for query in ("alpha", "beta", "gamma"):
            assert "guide.md" in await host._knowledge_base.search(query)
        assert not host.operations.usage.logical_calls()
        assert not host.operations.usage.attempts()
    finally:
        await host.shutdown()


async def test_trusted_gateway_and_desktop_signed_update(desktop):
    profile, resources, install = desktop
    host = await start_local(profile, install.root, resources, "1")
    try:
        assert host.operations.install == install
        record_index_route(host)
        proof = backup.read_record(install.state / "desktop-index.json")
        assert proof == {"key": "", "dimensions": 0, "binding": install.credentials_boundary()}
        with pytest.raises(StorageInUseError):
            acquire_storage(install.database)
        app = create_app()
        app.state.host = host
        for trusted in (False, True):
            gateway = protect(app, "offline", 9012, local=trusted)
            headers = {"Origin": DESKTOP_ORIGIN, "Authorization": "Bearer offline"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway),
                                         base_url="http://127.0.0.1:9012/api/v1/") as client:
                for url in ("operations/health", "operations/usage", "operations/backup-status"):
                    response = await client.get(url, headers=headers)
                    assert response.status_code == (200 if trusted else 403)
                    assert response.headers["cache-control"] == "no-store"
                    assert "private-settings" not in response.text
                    denied = await client.get(url, headers={**headers, "Authorization": "Bearer invalid"})
                    assert denied.status_code == 403
    finally:
        await host.shutdown()
    prepare_update(host)
    saved, = (install.root / "operations-backups").iterdir()
    manifest = backup.verify(saved)
    assert manifest["source"] == backup.source_state(install)
    assert "usage" in manifest["members"] and not (saved / "profile.bin").exists()
    private = install.root / "backups" / (install.root / "pending-update").read_text(encoding="ascii")
    assert (private / "complete").exists() and (private / "profile.bin").is_file()
    assert backup.last_verified(install)["schema"] == 13
    reopened = await start_local(profile, install.root, resources, "2")
    await reopened.shutdown()
    prepare_update(reopened)
    assert len(list((install.root / "operations-backups").iterdir())) == 2
    assert len(list((install.root / "backups").iterdir())) == 2
    assert not list((install.root / "backups").rglob("*.dotclaw-owner"))
    upgraded = await start_local(profile, install.root, resources, "3")
    await upgraded.shutdown()


@pytest.mark.parametrize("folder, startup", [("operations-backups", False), ("backups", False), ("backups", True)])
async def test_desktop_update_cannot_recreate_interrupted_foreign_root(
    desktop, installation, current, tmp_path, monkeypatch, folder, startup,
):
    from tests.operations.test_backup import _stage

    profile, resources, install = desktop
    (install.root / "version").write_text("1", encoding="ascii")
    host = await start_local(profile, install.root, resources, "1")
    await host.shutdown()
    foreign = replace(installation, runtime=install.root / folder)
    foreign.runtime.mkdir()
    content = foreign.runtime / "identity"
    content.write_bytes(b"archived")
    staged = _stage(foreign, tmp_path)
    content.write_bytes(b"current")
    publish = restore.publish

    def interrupt(source, target):
        publish(source, target)
        if source == foreign.runtime:
            raise InterruptedError

    with acquire_storage(foreign.database) as owner, monkeypatch.context() as fault:
        fault.setattr(restore, "publish", interrupt)
        review = restore.review(foreign, owner, staged=staged)
        with pytest.raises(InterruptedError):
            restore.switch(foreign, owner, review["confirm"], staged=staged)
    assert not foreign.runtime.exists()
    with pytest.raises(MaintenanceError, match="shared_resource"):
        if startup:
            opened = await start_local(profile, install.root, resources, "2")
            await opened.shutdown()
        else:
            prepare_update(host)
    for name in ("backups", "operations-backups", "pending-update"):
        assert not (install.root / name).exists()
    with acquire_storage(foreign.database) as owner:
        restore.recover(foreign, owner)
    assert content.read_bytes() == b"current"


async def test_occupied_workspace_not_adopted_during_registration(desktop):
    profile, resources, install = desktop
    (install.root / "workspace.txt").unlink()
    install.jobs.parent.mkdir()
    (install.jobs.parent / "original").write_bytes(b"keep")
    with pytest.raises(ProfileError, match="dotclaw-background"):
        await start_local(profile, install.root, resources, "1")
    assert not install.database.exists() and not install.state.exists()
    assert [item.name for item in install.jobs.parent.iterdir()] == ["original"]


async def test_new_workspace_first_start_does_not_reject_own_registration(desktop):
    profile, resources, install = desktop
    (install.root / "workspace.txt").unlink()
    host = await start_local(profile, install.root, resources, "1")
    try:
        assert host.operations.install == install
        assert not (install.root / "backups").exists()
    finally:
        await host.shutdown()


async def test_only_w_snapshot_or_stale_receipt_cannot_open_v12(desktop, tmp_path, monkeypatch):
    profile, resources, install = desktop
    timezone = ZoneInfo(install.timezone)
    store = SqlitePersonalTaskRepository(install.database, timezone)
    store._initialize_to_v10_sync()
    with closing(store._connect()) as db:
        migrate_v11(db, install.database)
        migrate_v12(db, timezone)
    private = install.root / "backups" / "private"
    private.mkdir(parents=True)
    (private / "complete").touch()
    pending = install.root / "pending-update"
    pending.write_text("private", encoding="ascii")
    monkeypatch.setattr(backup, "PROGRAM", "0.4.0")
    for name, reason in (("first", "backup_required"), ("latest", "backup_stale")):
        before = digest(install.database)
        with pytest.raises(PersonalTaskStorageError, match=reason):
            await start_local(profile, install.root, resources, "2")
        assert digest(install.database) == before and pending.exists()
        assert not (install.root / ".dotclaw").exists()
        with acquire_storage(install.database) as owner:
            backup.create(install, tmp_path / name, owner)
        if name == "first":
            with closing(store._connect()) as db:
                db.execute("UPDATE calendar_preferences SET version=version+1")
    host = await start_local(profile, install.root, resources, "2")
    try:
        assert not pending.exists()
        with closing(store._connect()) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        proof = backup.read_record(install.state / "upgrade-verified.json")
        assert proof["from"] == "0.4.0" and proof["to"] != proof["from"]
    finally:
        await host.shutdown()


async def test_revoke_preview_and_hide_delivery_existence(maintenance, current):
    from dataclasses import replace
    from dotclaw.operations.alerts import reconcile, Observation, Component, Evidence
    from dotclaw.runtime.domain.facts import RunOrigin, RunOriginKind
    from dotclaw.runtime.domain.scope import RunScope, RunScopeKind
    from tests.operations.test_web import _linked_work, _attempt, NOW, make_run

    _, ops, app = maintenance
    with closing(current._connect()) as db:
        _linked_work(db)
        reconcile(db,[Observation(Component.MODEL,'test',Evidence.FAILURE,NOW,'route_unavailable')],NOW,'gen')
    rootrun=replace(make_run("protected"),projection_session_id=None,origin=RunOrigin(RunOriginKind.SCHEDULED,"execution"),scope=RunScope(RunScopeKind.BACKGROUND,"job","execution"))
    child=replace(rootrun,run_id='protected-child',root_run_id='protected',parent_run_id='protected',scope=replace(rootrun.scope,context_id='delegation:protected-child'),origin=RunOrigin(RunOriginKind.DELEGATION,'delegate'))
    for run in (rootrun,child):
        await ops.repository.create_run(run)
        _attempt(ops.usage,run)
    headers={'Authorization':'Bearer test','Origin':DESKTOP_ORIGIN}
    for local in (True,False):
        gateway=protect(app,'test',9028,local=local)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=gateway),base_url='http://127.0.0.1:9028/api/v1/',headers=headers) as client:
            assert (await client.get('notifications')).json()['unread_count']==int(local)
            assert (await client.get('notifications/1')).status_code == (200 if local else 404)
            for suffix,payload in (('claim',{'channel':'browser'}),('report',{'status':'accepted','claim_id':'x'}),('verify',{'claim_id':'x'}),('retry',None)):
                url='notifications/{}/'+('deliveries/'+suffix if payload else 'retry-native')
                results=[]
                for key in (1,999):
                    response=await client.post(url.format(key),json=payload)
                    results.append((response.status_code,response.json()))
                assert results[0]==results[1],(suffix,results)
                if suffix in ('report','claim'): assert results[0][0]==404
            if not local:
                assert (await client.get('operations/usage',headers={'X-DotClaw-Operations':'1'})).status_code==403
                assert (await client.post('notifications/1/read')).status_code==404
                continue
            path='operations/runs/protected-child/diagnostic'
            assert (await client.get(path)).status_code==200
            page=(await client.get('operations/usage?limit=1')).json()
            assert page['next_cursor'] and page['totals']['attempts']==2,page.get('totals')
            ops.reports.visible=lambda db,key:False
            blocked=await client.get('operations/usage',params={'limit':1,'cursor':page['next_cursor']})
            assert blocked.status_code==422 and 'protected' not in blocked.text,(blocked.status_code,blocked.text[:100])
            assert (await client.get(path)).status_code==404
            assert (await client.get('operations/usage')).json()['totals']['attempts']==0
            assert 'protected' not in (await client.get('operations/runs')).text
    with closing(current._connect()) as db:
        assert not db.execute('SELECT 1 FROM notification_deliveries').fetchone()


def test_restored_media_can_be_read_and_extended(current, installation, tmp_path):
    from dotclaw.media.store import MediaStore
    from dotclaw.operations import restore
    from dotclaw.operations.admission import admit
    from tests.operations.test_backup import _stage

    stores = []
    for root in (installation.sessions / "one", installation.mutable["assistant_media"].parent):
        root.mkdir(parents=True)
        store = MediaStore(root)
        key = store.save(None, 0, "样本", [{"question": "一"}], "", b"original", "parsed")
        stores.append((store, key))
    staged = _stage(installation, tmp_path)
    for store, key in stores:
        store.save(key, 1, "样本", [], "变更", b"", "changed")
    with acquire_storage(installation.database) as owner:
        review = restore.review(installation, owner, staged=staged)
        restore.switch(installation, owner, review["confirm"], staged=staged)
        admit(installation.database, owner, installation)
        for store, key in stores:
            assert store.items()[0]["turns"] == [{"question": "一"}]
            assert store.read(key)["original"] == b"original"
            store.save(key, 1, "样本", [{"question": "二"}], "", b"", "new")
            assert store.read(key)["revision"] == 2 and store.read(key)["parsed"] == "new"
