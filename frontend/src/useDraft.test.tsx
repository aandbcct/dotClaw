import { act, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useDraft } from "./useDraft";

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.removeItem("dotclaw.drafts");
});

function workspaces() {
  return renderHook(() => ({ chat: useDraft("chat"), assistant: useDraft("assistant:personal") }));
}

it("普通与助理交替编辑、单侧清空和重载均保留另一侧草稿", () => {
  const first = workspaces();
  act(() => first.result.current.chat.setDraft("未发送的问题"));
  act(() => first.result.current.assistant.setDraft("附件引用"));
  first.unmount();
  const second = workspaces();
  expect(second.result.current.chat.draft).toBe("未发送的问题");
  expect(second.result.current.assistant.draft).toBe("附件引用");
  act(() => second.result.current.chat.setDraft(""));
  act(() => second.result.current.assistant.setDraft("确认后的转写"));
  second.unmount();
  const third = workspaces();
  expect(third.result.current.chat.draft).toBe("");
  expect(third.result.current.assistant.draft).toBe("确认后的转写");
  act(() => third.result.current.assistant.setDraft(""));
  act(() => third.result.current.chat.setDraft("新草稿"));
  third.unmount();
  const last = workspaces();
  expect(last.result.current.chat.draft).toBe("新草稿");
  expect(last.result.current.assistant.draft).toBe("");
});

it("新会话草稿迁移在保存失败后可重试，不覆盖期间更新的助理内容", () => {
  const view = workspaces();
  act(() => view.result.current.chat.setDraft("普通草稿", "new"));
  vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => { throw new DOMException("quota"); });
  act(() => {
    view.result.current.chat.setDraft("普通草稿", "created");
    view.result.current.chat.setDraft("", "new");
  });
  expect(view.result.current.chat.storageFailed).toBe(true);
  act(() => view.result.current.assistant.setDraft("保留"));
  act(() => view.result.current.chat.setDraft("再编辑"));
  expect(view.result.current.chat.storageFailed).toBe(false);
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({
    created: "普通草稿", chat: "再编辑", "assistant:personal": "保留",
  });
});

it("存储暂时不可读时保留原值并提示，不用空表覆盖草稿", () => {
  const view = workspaces();
  act(() => view.result.current.chat.setDraft("聊天保留"));
  vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => { throw new DOMException("blocked"); });
  act(() => view.result.current.assistant.setDraft("助理待保存"));
  expect(view.result.current.assistant.storageFailed).toBe(true);
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({ chat: "聊天保留" });
  act(() => view.result.current.assistant.setDraft("重试成功"));
  expect(view.result.current.assistant.storageFailed).toBe(false);
  expect(JSON.parse(localStorage.getItem("dotclaw.drafts")!)).toEqual({ chat: "聊天保留", "assistant:personal": "重试成功" });
});
