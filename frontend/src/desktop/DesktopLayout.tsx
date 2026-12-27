import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import {
  Activity, Archive, Bell, Blocks, Check, ChevronDown, CircleAlert, Ellipsis, FolderClock, Globe, ListChecks,
  MessageCircle, Monitor, PanelLeft, PanelsTopLeft, Search, Settings2, Sparkles, SquarePen, X,
} from "lucide-react";
import { Dialog } from "../Dialog";
import { SearchDialog } from "../SearchDialog";
import { readPreference, writePreference } from "../preferences";
import type { SearchHit, SessionSummary } from "../types";

const sections = {
  assistant: { title: "个人助理", icon: Sparkles },
  tasks: { title: "事务", icon: ListChecks },
  background: { title: "后台任务", icon: Blocks },
  notifications: { title: "通知", icon: Bell },
  operations: { title: "运行维护", icon: Activity },
};
type Section = keyof typeof sections;
type Tab = Section | "new" | `chat:${string}`;

export interface LayoutProps {
  children: ReactNode;
  operationsEnabled?: boolean;
  theme: "dark" | "light";
  active: Section | "chat";
  selectedId: string | null;
  sessions: SessionSummary[];
  preview?: (id: string) => string | undefined;
  pinned: string[];
  activeIds: string[];
  unread: number;
  syncError: string;
  loading: boolean;
  sessionError: string;
  onRetrySessions: () => void;
  onNew: () => void;
  onOpen: (session: SessionSummary) => void;
  onMenu: (session: SessionSummary) => void;
  onSelectHit: (hit: SearchHit) => void;
  onNavigate: (page: Section) => void;
  onSettings: () => void;
}

function sessionTime(value: string) {
  const time = new Date(value);
  const minutes = Math.floor((Date.now() - time.getTime()) / 60000);
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return minutes + "分";
  if (minutes < 1440) return Math.floor(minutes / 60) + "时";
  return (time.getMonth() + 1) + "/" + time.getDate();
}

/** 已打开的页面只记录导航历史，关闭入口不删除数据或中断运行。 */
export function DesktopLayout({ children, theme, active, selectedId, sessions, preview, pinned, activeIds,
  unread, syncError, loading, sessionError, onRetrySessions, onNew, onOpen, onMenu, onSelectHit, onNavigate, onSettings,
  local, host, notice, clearNotice, operationsEnabled,
}: LayoutProps & { local: boolean; host: string; notice: string; clearNotice: () => void }) {
  const [compact, setCompact] = useState(() => readPreference("dotclaw.desktop.compact", false));
  const [narrow, setNarrow] = useState(() => window.innerWidth < 920);
  const [drawer, setDrawer] = useState(false);
  const [search, setSearch] = useState(false);
  const [archived, setArchived] = useState(false);
  const maintenance = local && operationsEnabled;
  const current: Tab = active === "operations" && !maintenance ? "assistant"
    : active === "chat" ? selectedId ? `chat:${selectedId}` : "new" : active;
  const [opened, setOpened] = useState<Tab[]>(["assistant"]);
  const switcher = useRef<HTMLDivElement>(null);
  const rail = narrow || compact;
  const tabs = opened.filter((tab) => {
    if (tab === "operations") return maintenance;
    if (tab === "new") return active !== "chat" || !selectedId;
    return !tab.startsWith("chat:") || sessions.some((s) => s.id === tab.slice(5));
  });
  if (!tabs.includes(current)) tabs.push(current);
  useLayoutEffect(() => {
    if (opened.length !== tabs.length || opened.some((tab, i) => tab !== tabs[i])) setOpened(tabs);
  }, [current, sessions, maintenance]);
  useLayoutEffect(() => { switcher.current?.hidePopover?.(); }, [current]);
  useEffect(() => {
    const size = () => { setNarrow(window.innerWidth < 920); setDrawer(false); };
    window.addEventListener("resize", size);
    return () => window.removeEventListener("resize", size);
  }, []);

  function go(tab: Tab) {
    switcher.current?.hidePopover?.();
    setDrawer(false);
    setSearch(false);
    if (tab === "new") { onNew(); return; }
    if (tab === "operations" && !maintenance) return;
    if (tab === "assistant" || tab === "tasks" || tab === "notifications" || tab === "background" || tab === "operations") {
      onNavigate(tab);
      return;
    }
    const session = sessions.find((item) => item.id === tab.slice(5));
    if (session) onOpen(session);
  }
  function closeTab(tab: Tab) {
    if (tab === "assistant") return;
    if (current === tab) go(tabs[tabs.indexOf(tab) - 1]);
    setOpened(tabs.filter((item) => item !== tab));
  }
  function toggleNav() {
    if (narrow) setDrawer(!drawer);
    else { setCompact(!compact); writePreference("dotclaw.desktop.compact", !compact); }
  }
  function quickOpen() { setDrawer(false); setSearch(true); }
  function settings() { setDrawer(false); setSearch(false); onSettings(); }
  const shortcut = useEffectEvent((event: KeyboardEvent) => {
    if (event.defaultPrevented || event.isComposing || !event.ctrlKey || event.altKey || document.querySelector("dialog[open]")) return;
    if (event.shiftKey && event.key !== "Tab") return;
    switch (event.key.toLowerCase()) {
      case "k": quickOpen(); break;
      case "n": go("new"); break;
      case "b": toggleNav(); break;
      case ",": settings(); break;
      case "tab": go(tabs[(tabs.indexOf(current) + tabs.length + (event.shiftKey ? -1 : 1)) % tabs.length]); break;
      case "w": closeTab(current); break;
      default: return;
    }
    event.preventDefault();
  });
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => shortcut(event);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const pages = (Object.keys(sections) as Section[]).filter((id) => id !== "operations" || maintenance);
  const visible = sessions.filter((session) => Boolean(session.archived) === archived);
  const grouped = archived ? [["已归档", visible] as const] : [
    ["置顶", visible.filter((s) => pinned.includes(s.id))] as const,
    ["最近对话", visible.filter((s) => !pinned.includes(s.id))] as const,
  ];
  const toggleTitle = narrow ? "打开会话列表" : compact ? "展开侧栏" : "折叠侧栏";
  const connection = local ? "本机工作区" : "外部服务 · " + host;
  function label(session: SessionSummary) {
    if (session.title !== "新对话") return session.title;
    // 只展示已在当前窗口加载过的首条消息，不另外传输或持久化正文。
    return preview?.(session.id)?.trim().split("\n")[0].slice(0, 48) || "对话 · " +
      new Date(session.created_at).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function navigation(small: boolean) {
    return <>
      <nav className="desk-nav" aria-label="切换工作区">
        <button type="button" className="desk-assistant" aria-label="个人助理" title="个人助理" aria-pressed={active === "assistant"} onClick={() => go("assistant")}>
          <Sparkles />{!small && <span>个人助理</span>}
        </button>
        <button type="button" aria-label="新对话" title="新对话  Ctrl+N" onClick={() => go("new")} aria-pressed={current === "new"}>
          <SquarePen />{!small && <><span>新对话</span><kbd>Ctrl N</kbd></>}
        </button>
        <button type="button" aria-label="快速跳转" title="搜索对话与快速跳转  Ctrl+K" onClick={quickOpen}>
          <Search />{!small && <><span>搜索</span><kbd>Ctrl K</kbd></>}
        </button>
        {pages.filter((id) => id !== "assistant").map((id) => {
          const { title, icon: Icon } = sections[id];
          const notifications = id === "notifications";
          const label = title + (notifications && unread ? "，" + unread + " 条未读" : "");
          return <button key={id} type="button" aria-label={label} aria-pressed={active === id}
            title={notifications && syncError ? "通知同步失败 · " + syncError : label} onClick={() => go(id)}>
            <Icon />{!small && <span>{title}</span>}
            {notifications && (syncError ? <CircleAlert className="desk-sync-error" aria-label="通知同步失败" /> :
              unread > 0 && <b className="desk-unread">{unread > 99 ? "99+" : unread}</b>)}
          </button>;
        })}
      </nav>
      {small ? <button type="button" className="desk-recent" title="会话列表" aria-label="会话列表" onClick={toggleNav}><FolderClock /></button> :
        <nav className="desk-sessions" aria-label="会话列表">
          {sessionError && <button type="button" disabled={loading} title={sessionError} onClick={onRetrySessions}>
            <CircleAlert />重试读取会话
          </button>}
          {grouped.map(([heading, items]) => (!items.length && heading === "置顶") ? null :
            <section key={heading}>
              <h2>{heading}{heading !== "置顶" && <button type="button" title={archived ? "返回最近会话" : "已归档"}
                aria-label={archived ? "返回最近会话" : "已归档"} onClick={() => setArchived(!archived)}>
                {archived ? <FolderClock /> : <Archive />}
              </button>}</h2>
              {!items.length && !sessionError && <p>{loading ? "正在读取…" : archived ? "暂无归档会话" : "暂无最近对话"}</p>}
              {items.map((session) => {
                const more = () => { setDrawer(false); onMenu(session); };
                return <div key={session.id} className="desk-thread" onContextMenu={(event) => { event.preventDefault(); more(); }}>
                  <button type="button" aria-current={current === "chat:" + session.id ? "page" : undefined}
                    onClick={() => go(`chat:${session.id}`)} title={label(session)} aria-label={label(session)}>
                    {activeIds.includes(session.id) && <i role="img" aria-label="运行未结束" />}
                    <span>{label(session)}</span><time dateTime={session.updated_at}>{sessionTime(session.updated_at)}</time>
                  </button>
                  <button type="button" aria-label={"更多操作：" + label(session)} onClick={more}><Ellipsis /></button>
                </div>;
              })}
            </section>)}
        </nav>}
      <div className="desk-bottom">
        <button type="button" title={connection + " · 设置  Ctrl+,"} aria-label="连接与桌面设置" onClick={settings} className="desk-connection">
          {small ? <Settings2 /> : <>{local ? <Monitor /> : <Globe />}<span>{local ? "本机工作区" : "外部工作区"}</span><Settings2 /></>}
        </button>
      </div>
    </>;
  }

  return <div className={"desktop-shell" + (narrow ? " desk-narrow" : compact ? " desk-compact" : "")} data-theme={theme}>
    <aside className="desk-sidebar" aria-label="工作区导航">
      <div className="desk-sidehead">
        <button type="button" aria-label={toggleTitle} title={toggleTitle + "  Ctrl+B"} onClick={toggleNav}><PanelLeft /></button>
        <button type="button" className="desk-switch" aria-label="已打开的页面" title="切换已打开的页面  Ctrl+Tab" popoverTarget="opened-pages">
          <PanelsTopLeft />{!rail && <><span>已打开</span><b>{tabs.length}</b><ChevronDown /></>}
        </button>
      </div>
      {!narrow && navigation(compact)}
    </aside>
    <div popover="auto" className="desk-switcher" ref={switcher} id="opened-pages" role="navigation" aria-label="打开的页面">
      <header>已打开的页面<kbd>Ctrl Tab</kbd></header>
      {tabs.map((tab) => {
        const session = sessions.find((s) => s.id === tab.slice(5));
        const { icon: Icon, title } = tab === "new" || tab.startsWith("chat:") ?
          { icon: MessageCircle, title: session ? label(session) : "新对话" } : sections[tab as Section];
        return <div key={tab} className="desk-tab" onAuxClick={(e) => { if (e.button === 1) closeTab(tab); }}>
          <button type="button" aria-current={current === tab ? "page" : undefined} aria-label={"切换标签：" + title} title={title} onClick={() => go(tab)}>
            <Icon /><span>{title}</span>{current === tab && <Check />}
          </button>
          {tab !== "assistant" && <button type="button" aria-label={"关闭标签：" + title} title="关闭标签  Ctrl+W" onClick={() => closeTab(tab)}><X /></button>}
        </div>;
      })}
    </div>
    <div className="desktop-stage">
      {notice && <div role="status" className="desk-notice"><CircleAlert /><span>{notice}</span><button type="button" aria-label="关闭提示" onClick={clearNotice}><X /></button></div>}
      {children}
    </div>
    {drawer && <Dialog title="会话导航" className="desk-drawer" onClose={() => setDrawer(false)}>{navigation(false)}</Dialog>}
    {search && <SearchDialog onClose={() => setSearch(false)} onSelect={(hit) => { setSearch(false); onSelectHit(hit); }}
      actions={[
        { title: "新对话", icon: <SquarePen />, select: () => go("new") },
        ...pages.map((page) => {
          const { title, icon: Icon } = sections[page];
          return { title, icon: <Icon />, select: () => go(page) };
        }),
        { title: "连接与桌面设置", icon: <Settings2 />, select: settings },
        ...sessions.filter((s) => !s.archived).slice(0, 6).map((s) => ({ title: label(s), icon: <MessageCircle />, select: () => go(`chat:${s.id}`), recent: true })),
      ]} />}
  </div>;
}
