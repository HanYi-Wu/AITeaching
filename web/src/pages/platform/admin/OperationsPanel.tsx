import { useEffect, useState } from "react";
import { platformRequest } from "../../../platform/platformRequest";

type Status = {
  exam_priority?: boolean;
  schema?: number; pool?: {busy: number; waiting: number} | null;
  ocr?: {mode: string; busy?: boolean; waiting?: number};
  presence?: "sqlite" | "mysql" | "fallback";
  active: number; requests: number; p95_ms: number | null; server_errors: number;
  errors: {route: string; status: number}[];
  free: number; db_bytes: number; copies: number; automatic: boolean; last: string | null;
};
type Counts = { users: number; student_attempts: number; student_answers: number; checked_tables?: number; rollback_schema?: number };
const read = (signal?: AbortSignal) => platformRequest<Status>("/api/admin/system/operations", { signal });

export function OperationsPanel() {
  const [info, setInfo] = useState<Status | null>(null);
  const [busy, setBusy] = useState("读取中…");
  const [message, setMessage] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    void read(controller.signal).then(data => { if (!controller.signal.aborted) setInfo(data); })
      .catch(() => { if (!controller.signal.aborted) setMessage("运行状态暂不可用。"); })
      .finally(() => { if (!controller.signal.aborted) setBusy(""); });
    return () => controller.abort();
  }, []);

  async function run(action: "refresh" | "backup" | "rehearse") {
    setBusy({refresh: "刷新中…", backup: "备份中…", rehearse: "校验中…"}[action]);
    setMessage("");
    try {
      if (action !== "refresh") {
        const counts = await platformRequest<Counts>("/api/admin/system/backup?rehearse=" + (action === "rehearse"), {method: "POST"});
        setMessage((action === "backup" ? "备份成功" : "临时副本校验通过") +
          "：账户 " + counts.users + "，答卷 " + counts.student_attempts + "，题目作答记录 " + counts.student_answers + "。" +
          (counts.checked_tables ? `已对比 ${counts.checked_tables} 张业务表，副本可回退到数据库版本 ${counts.rollback_schema}。` : ""));
      }
      try { setInfo(await read()); }
      catch { setMessage(previous => previous + "运行状态刷新失败。"); }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "操作失败。");
    } finally { setBusy(""); }
  }
  const button = "or-button or-button-outline p-2 text-sm disabled:opacity-50";
  return <section aria-labelledby="ops-heading" className="mb-4 rounded-xl border p-4 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 id="ops-heading" className="text-base font-semibold">运行状态与备份</h2>
      <button className={button} disabled={!!busy} onClick={() => void run("refresh")}>刷新状态</button>
    </div>
    {info && <>
      <p className="mt-1 text-xs text-or-muted">当前服务进程 · 最近 5 分钟 · 最多统计 2,000 次接口请求</p>
      <dl className="my-3 grid grid-cols-2 gap-3 lg:grid-cols-4">
        {Object.entries({"活跃账户": info.active, "请求次数": info.requests, "响应耗时 P95": info.p95_ms == null ? "—" : info.p95_ms + " ms",
          "服务端错误": info.server_errors}).map(([key, value]) => <div key={key}>
          <dt className="text-xs text-or-muted">{key}</dt><dd className="mt-1 text-lg font-semibold tabular-nums">{value}</dd>
        </div>)}
      </dl>
      {info.exam_priority && <p role="status" className="mb-2 text-or-warning">集中保存或收卷中，后台导出和预批改暂缓。</p>}
      {info.schema && <div className="mb-3 grid gap-2 text-xs sm:grid-cols-2">
        <p>业务库 · SQLite v{info.schema}</p>
        <p>答题连接 · {info.pool ? `使用 ${info.pool.busy}/5，等待 ${info.pool.waiting}` : "按需连接"}</p>
        <p>在线心跳 · {info.presence === "fallback" ? "MySQL 不可用，已切回本地" : info.presence === "mysql" ? "MySQL" : "SQLite"}</p>
        <p>图片识别 · {info.ocr?.mode === "worker" ? `独立服务${info.ocr.busy ? "识别中" : "空闲"}，等待 ${info.ocr.waiting}` :
          info.ocr?.mode === "local" ? "本机模式" : "服务不可用，可人工批改"}</p>
      </div>}
      {info.errors?.length > 0 && <details className="mb-3"><summary>最近的错误接口</summary>
        {info.errors.map((error, i) => <p key={i} className="break-all font-mono">{error.status} {error.route}</p>)}</details>}
      <p className="border-t pt-3">数据库 {(info.db_bytes / 1024**2).toFixed(1)} MB · 磁盘可用 {(info.free / 1024**3).toFixed(1)} GB</p>
      <p className="mt-1">每日备份{info.automatic ? "已开启" : "已关闭"} · {info.copies} 份 · {info.last ? "最近一次 " + new Date(info.last).toLocaleString() : "暂无备份"}</p>
      <p className="mt-1 text-xs leading-relaxed text-or-muted">只备份平台数据库，不含题库文件与图片。按星期轮换，手动备份会替换当天副本。演练只在临时目录校验最新副本，不改动线上数据。</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <button className={button} disabled={!!busy} onClick={() => void run("backup")}>立即备份</button>
        <button className={button} disabled={!!busy || !info.copies} onClick={() => void run("rehearse")}>恢复演练</button>
      </div>
    </>}
    {(busy || message) && <p className="mt-2" role="status">{busy || message}</p>}
  </section>;
}
