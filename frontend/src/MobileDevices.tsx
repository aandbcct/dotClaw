import { useEffect, useRef, useState } from "react";
import { requestJson } from "./api";
import "./mobileDevices.css";

const root = "/api/v1/mobile-admin";
interface Access { enabled: boolean; url: string | null; addresses: string[]; lan_address: string | null; error: string | null }
interface Device { id: string; label: string }
interface Directory {
  active: Device | null;
  invitation: { id: string; expires_at: string; pending: (Device & { code: string }) | null } | null;
}
interface Invitation { id: string; qr: string; payload: string }

export function changeMobileAdmin<T>(path: string, method: "POST" | "DELETE" | "PUT", data: Record<string, string | boolean> = {}) {
  return requestJson<T>(root + path, { method, headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data), cache: "no-store", redirect: "error" });
}

/** 只在本机设置页保留二维码。刷新页面后仍可拒绝或核对已经提交的申请。 */
export function MobileDevices() {
  const [access, setAccess] = useState<Access>();
  const [address, setAddress] = useState("");
  const [devices, setDevices] = useState<Directory>();
  const [invitation, setInvitation] = useState<Invitation>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  const [revoking, setRevoking] = useState(false);
  const generation = useRef(0);
  const invite = devices?.invitation;
  const pending = invite?.pending;
  const active = devices?.active;

  useEffect(() => {
    const current = ++generation.current;
    const controller = new AbortController();
    let timer: number | undefined;
    async function read() {
      let accessRead = false;
      try {
        const options = { signal: controller.signal, cache: "no-store" as const };
        const value = await requestJson<Access>(root + "/access", options);
        if (current !== generation.current || controller.signal.aborted) return;
        accessRead = true;
        setAccess(value);
        // 轮询期间另一页可能已绑定并停用，旧邀请不能作为重新开启的依据。
        if (!value.enabled) setDevices(undefined);
        setAddress((old) => value.lan_address || old || value.addresses[0] || "");
        const entries = await requestJson<Directory>(root + "/devices", options);
        if (current !== generation.current || controller.signal.aborted) return;
        setDevices(entries);
        if (!entries.invitation || entries.invitation.pending) setInvitation(undefined);
        if (entries.invitation) timer = window.setTimeout(() => void read(), 1500);
      } catch (reason) {
        if (current === generation.current && !controller.signal.aborted) {
          const message = accessRead ? "设备列表读取失败" : "手机访问状态读取失败";
          setError(reason instanceof Error ? message + "，" + reason.message : message);
          if (!accessRead) setAccess(undefined);
          setDevices(undefined);
          setInvitation(undefined);
        }
      }
    }
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [revision]);

  function refresh() {
    ++generation.current;
    setAccess(undefined);
    setDevices(undefined);
    setRevoking(false);
    setRevision((value) => value + 1);
  }

  async function change(path: string, method: "POST" | "DELETE" | "PUT", data?: Record<string, string | boolean>) {
    ++generation.current;
    setBusy(true);
    setError("");
    try {
      const result = await changeMobileAdmin<Invitation>(path, method, data);
      setInvitation(path === "/invites" ? result : undefined);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "操作结果未确认，请刷新");
    } finally {
      refresh();
      setBusy(false);
    }
  }

  return <section className="mobile-devices">
    <header><h3>手机访问</h3><span className={access?.enabled ? "online" : ""}>{!access ? (error ? "状态未知" : "读取中") : access.enabled ? "已开启" : "已关闭"}</span></header>
    <p className="muted">让同一局域网内的 Android 手机接续这台电脑上的个人助理。电脑关机或休眠时，手机只能查看缓存和起草。</p>
    {(error || access?.error) && <div role="alert" className="inline-error">{error || access?.error}</div>}
    <fieldset disabled={busy}>
      {access && <div className="mobile-address">
        {access.enabled ? <strong>{access.url}</strong> : <label>本机局域网 IP
          <input list="mobile-addresses" placeholder="例如 192.168.1.20" value={address} onChange={(event) => setAddress(event.target.value)} />
          <datalist id="mobile-addresses">{access.addresses.map((value) => <option value={value} key={value} />)}</datalist>
        </label>}
        {!access.enabled && !devices && <span className="muted">读取绑定信息后才能开启访问。</span>}
        <button className={access.enabled ? "" : "primary"} type="button" disabled={!access.enabled && (!devices || !address.trim())}
          onClick={() => void change("/access", "PUT", access.enabled ? { enabled: false } : { enabled: true, lan_address: address.trim() })}>
          {access.enabled ? "停用访问" : "开启访问"}
        </button>
      </div>}
      {active ? <div className="settings-card">
        <strong>{active.label}</strong><p className="muted">已绑定 · 暂停访问会保留绑定。更换手机前请先撤销。</p>
        {revoking ? <><p>立即停止这台手机的新请求。已接收的工作会继续，离线缓存将在手机重新联网并确认撤销后清理。</p>
          <button type="button" onClick={() => setRevoking(false)}>取消</button>
          <button type="button" className="danger" onClick={() => void change("/devices/" + active.id, "DELETE")}>确认撤销</button></>
          : <button type="button" onClick={() => setRevoking(true)}>撤销绑定</button>}
      </div> : devices && access?.enabled && <div className="settings-card">
        <strong>绑定一台你信任的手机</strong>
        <p className="muted">手机可读助理历史、查看个人事务，并以你的身份发消息。已授权的工具可能直接执行。离线缓存无法即时擦除。</p>
        {invite && pending ? <div>
          <p>请核对 <strong>{pending.label}</strong> 上的六位数字。只有两端一致时才确认。</p>
          <output className="mobile-code">{pending.code}</output>
          <button type="button" className="primary" onClick={() => void change("/invites/" + invite.id + "/confirm", "POST", { device_id: pending.id })}>核对一致，允许绑定</button>
        </div> : invitation && invite?.id === invitation.id ? <>
          <img width="246" height="246" src={invitation.qr} alt="手机配对二维码" />
          <p>用 dotClaw 扫码，有效至 {new Date(invite.expires_at).toLocaleTimeString()}。请勿分享。</p>
          <details><summary>无法扫码时查看配对内容</summary><textarea aria-label="一次性配对内容" readOnly value={invitation.payload} /></details>
        </> : <button type="button" className="primary" onClick={() => void change("/invites", "POST")}>{invite ? "重新生成二维码" : "生成配对二维码"}</button>}
        {invite && <button type="button" onClick={() => void change("/invites/" + invite.id, "DELETE")}>{pending ? "拒绝申请" : "取消邀请"}</button>}
      </div>}
      <button type="button" onClick={() => { setError(""); refresh(); }}>刷新状态</button>
    </fieldset>
  </section>;
}
