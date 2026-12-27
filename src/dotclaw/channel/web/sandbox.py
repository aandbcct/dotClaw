"""前台只允许下载本会话成功导出的同一版本文件。"""

import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import quote

from fastapi import Response

from ...bootstrap.application_host import ApplicationHost
from ...runtime.domain.scope import RunScopeKind
from ...runtime.domain.tool_recovery import ToolCallState, ToolOutcomeStatus
from ...tools.sandbox.files import OUTPUT_LIMIT, read_regular, relative_file
from ...tools.sandbox.tools import EXPORT


async def sandbox_download(host: ApplicationHost, session_id: str, run_id: str, token: str) -> Response | None:
    """外部只传调用标识的摘要。文件名来自成功调用，工作区来自冻结策略。"""
    run = await host.session_interaction.get_run(session_id, run_id)
    if (run is None or run.scope.kind is not RunScopeKind.SESSION
            or not run.execution_binding or not run.execution_binding.sandbox_id):
        return None
    ledger = await host.run_repository.load_tool_ledger(run.scope, run_id)
    if not ledger:
        return None
    for record in ledger.calls:
        if (record.call.name != EXPORT or record.state is not ToolCallState.SUCCEEDED
                or not record.result or record.result.status is not ToolOutcomeStatus.COMPLETED
                or hashlib.sha256(record.call.call_id.encode()).hexdigest() != token):
            continue
        receipt = json.loads(record.result.output)
        name = relative_file(record.call.arguments["filename"], flat=True)
        relative = Path("sandbox-results") / run.execution_binding.sandbox_id / name
        if receipt["path"] != relative.as_posix():
            return None
        root = Path(run.policy.policy_data["resource_policy"]["workspace_root"])
        try:
            data = await asyncio.to_thread(read_regular, root / relative, OUTPUT_LIMIT)
        except (ValueError, OSError):
            return None
        if len(data) != receipt["size_bytes"] or hashlib.sha256(data).hexdigest() != receipt["sha256"]:
            return None
        return Response(data, media_type="application/octet-stream", headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name.name, safe=""),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
        })
    return None
