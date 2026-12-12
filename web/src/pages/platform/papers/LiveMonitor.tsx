import { useEffect, useState } from "react";
import { platformRequest } from "../../../platform/platformRequest";

const states = { not_started: "未开始", in_progress: "作答中", silent: "连接待确认", submitted: "已交卷" };
type Entry = {id: string; display_name: string; student_no: string; saved: number; status: keyof typeof states; switches: number; signals: number};
type Snapshot = {items: Entry[]; checked_at: string};

export function LiveMonitor({ publication }: { publication: string }) {
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [error, setError] = useState(false);
  const [filter, setFilter] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    async function update() {
      if (pending || document.hidden) return;
      pending = true;
      try {
        const data = await platformRequest<Snapshot>("/api/teacher/publications/" + encodeURIComponent(publication) + "/monitor", { signal: controller.signal });
        if (!controller.signal.aborted) { setSnapshot(data); setError(false); }
      } catch { if (!controller.signal.aborted) setError(true); }
      finally { pending = false; }
    }
    void update();
    const interval = window.setInterval(update, 10000);
    return () => { controller.abort(); clearInterval(interval); };
  }, [publication]);
  const items = snapshot?.items ?? [];
  return <section className="mt-3 space-y-3 rounded-xl border bg-or-card p-3 text-sm" data-agent-private="">
    <p role="status" className="text-xs text-or-muted">{error ? "刷新失败，正在重试。" : snapshot ? "更新于 " + new Date(snapshot.checked_at).toLocaleTimeString() : "读取中…"} 每 10 秒刷新，超过 75 秒未收到信号请核实连接。事件仅供复核。</p>
    <div className="flex flex-wrap gap-2">
      {Object.entries({"": "全部", ...states, review: "需复核"}).map(([key, title]) => <button type="button" key={key} aria-pressed={key===filter}
        className={"or-button px-2 py-1 text-xs " + (key===filter ? "or-button-primary" : "or-button-outline")}
        onClick={() => setFilter(key)}>{title} {items.filter(row => matches(row, key)).length}</button>)}
    </div>
    <div className="max-h-72 overflow-auto">
      {items.filter(row => matches(row, filter)).map(row => <div key={row.id} className="flex flex-wrap items-center justify-between gap-2 border-t py-2">
        <span>{row.display_name} · {row.student_no}</span><span>{states[row.status] ?? row.status}</span>
        <span className="text-xs text-or-muted">已存 {row.saved} 题 · 切屏 {row.switches} 次 · 节奏提示 {row.signals} 次</span>
      </div>)}
    </div>
  </section>;
}
function matches(row: Entry, key: string) {
  return !key || (key === "review" ? row.signals + row.switches > 0 : row.status === key);
}
