import { createContext, useContext } from "react";

// 入口由当前的工作台连接提供，独立渲染和外部连接都不展示。
export const OpenRunDiagnostic = createContext<((runId: string) => void) | undefined>(undefined);

export function RunDiagnosticLink({ runId, onLeave }: { runId: string; onLeave?: () => void }) {
  const open = useContext(OpenRunDiagnostic);
  if (!open) return null;
  return <button type="button" onClick={() => { onLeave?.(); open(runId); }}>查看运行诊断</button>;
}
