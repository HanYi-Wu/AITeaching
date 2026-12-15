import { useEffect, useState } from "react";
import { ContentWithPrimeBrush as Content } from "../../../components/ContentWithPrimeBrush";
import { formatAnswerLogic } from "../../../lib/answerLogic";
import { platformRequest, buildQuery } from "../../../platform/platformRequest";
import type { StudentResultRecord } from "../../../platform/auth";
import { MistakeAiPanel, MistakeHintButton, useStudentAiStatus } from "./StudentAiAssist";

type Entry = {
  id: string; title: string; subject?: string; question_id: string; attempt_id: string;
  stage: number; frequency: number; due_at: string | null; tags: string[]; recipient_scope: string;
};
type Question = StudentResultRecord["answers"][number];

export function MistakeBook() {
  const [items, setItems] = useState<Entry[]>([]);
  const [status, setStatus] = useState("加载错题…");
  const [filter, setFilter] = useState("");
  const [onlyDue, setOnlyDue] = useState(false);
  const [revision, reload] = useState(0);
  const [active, setActive] = useState("");
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const abort = new AbortController();
    const timer = window.setInterval(() => setNow(Date.now()), 30000);
    void platformRequest<{items: Entry[]}>("/api/student/mistakes", {signal: abort.signal})
      .then(data => { if (!abort.signal.aborted) { setItems(data.items); setStatus(""); } })
      .catch(() => { if (!abort.signal.aborted) setStatus("读取失败，请刷新。"); });
    return () => { abort.abort(); clearInterval(timer); };
  }, [revision]);
  const due = (item: Entry) => !item.due_at || Date.parse(item.due_at) <= now;
  const visible = items.filter(item => (!onlyDue || due(item)) &&
    [item.subject, item.title, item.question_id, ...item.tags].join(" ").toLowerCase().includes(filter.trim().toLowerCase()));
  return <section className="space-y-3 rounded-2xl border bg-or-card p-4" aria-label="错题本">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold">错题本 · {items.length} 题</h2>
      <button className="or-button or-button-outline px-3 py-1" onClick={() => reload(v => v+1)}>刷新</button>
    </div>
    <p className="text-sm text-or-muted">仅收录已发布成绩的错题。自评不改分；掌握后按 1、3、7、14、30 天复习，仍有疑问则 10 分钟后重看。</p>
    <div className="flex flex-wrap items-center gap-3">
      <input className="min-w-0 flex-1 rounded-lg border bg-or-page p-2 text-sm" aria-label="搜索错题" placeholder="学科、知识点、试卷或题号" value={filter} onChange={e => setFilter(e.target.value)} />
      <label className="text-sm"><input type="checkbox" checked={onlyDue} onChange={e => setOnlyDue(e.target.checked)} /> 只看到期 · {items.filter(due).length}</label>
    </div>
    {status || !visible.length ? <p role="status">{status || "暂无匹配的错题。"}</p> : null}
    {visible.map(item => <article key={item.id} className="rounded-xl border p-3">
      <button type="button" aria-expanded={item.id === active} className="flex w-full flex-wrap items-center justify-between gap-2 text-left text-sm"
        onClick={() => setActive(active === item.id ? "" : item.id)}>
        <span className="min-w-0 break-all">{item.title} · {item.question_id.split("/").pop()} {item.recipient_scope==="student" && "· 个人练习"}
          <span className="block text-xs text-or-muted">{[item.subject,...item.tags].filter(Boolean).join(" · ")} · 错 {item.frequency} 次</span></span>
        <span className="text-or-primary">{active === item.id ? "收起" : due(item) ? "开始复习" : "下次 " + new Date(item.due_at!).toLocaleString()}</span>
      </button>
      {active === item.id && <Review entry={item} onReviewed={record => {
        setItems(rows => rows.map(r => r.id === item.id ? {...r,...record} : r));
        setNow(Date.now()); setActive("");
      }} />}
    </article>)}
  </section>;
}

function Review({ entry, onReviewed }: {entry: Entry; onReviewed: (record: Pick<Entry, "stage" | "due_at">) => void}) {
  const aiStatus = useStudentAiStatus();
  const [question, setQuestion] = useState<Question>();
  const [show, setShow] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const abort = new AbortController();
    void platformRequest<{results: StudentResultRecord[]}>("/api/student/results" + buildQuery({attempt_id: entry.attempt_id}), {signal: abort.signal})
      .then(data => {
        const found = data.results[0]?.answers.find(a => a.question_id === entry.question_id && a.is_correct === false);
        if (!found) throw new Error();
        setQuestion(found);
      }).catch(() => { if (!abort.signal.aborted) setError("该题当前不可用，请刷新。"); });
    return () => abort.abort();
  }, [entry.attempt_id, entry.question_id]);
  async function rate(understood: boolean) {
    setBusy(true);
    try {
      onReviewed(await platformRequest("/api/student/mistakes/" + encodeURIComponent(entry.id) + "?understood=" + understood, {method:"POST"}));
    } catch { setError("复习记录未保存，请重试。"); } finally { setBusy(false); }
  }
  if (!question) return <p role="status">{error || "读取题目…"}</p>;
  return <div className="mt-3 space-y-3 border-t pt-3 text-sm">
    <Content text={question.content || question.question_id} />
    {Object.entries(question.options ?? {}).map(([key, text]) => <Content key={key} text={key + ". " + text} />)}
    <textarea rows={2} className="w-full rounded-lg border bg-or-page p-2" aria-label="复习作答" placeholder="先独立作答，再对照解析（仅作草稿，关闭清空）" />
    {!show ? <div className="flex flex-wrap items-start gap-2">
      <button className="or-button or-button-primary p-2" onClick={() => setShow(true)}>对照答案</button>
      <MistakeHintButton attemptId={entry.attempt_id} questionId={entry.question_id} status={aiStatus} />
    </div> : <>
      <Content text={"上次作答：" + formatAnswerLogic(String(question.answer ?? (question.image_count ? "图片作答" : "未答")))} />
      <Content text={"参考答案：" + formatAnswerLogic(String(question.correct_answer ?? "见教师反馈"))} />
      <Content text={[question.analysis, question.feedback].filter(Boolean).join("\n")} />
      <MistakeAiPanel attemptId={entry.attempt_id} questionId={entry.question_id} questionType={question.type} status={aiStatus} />
      <div className="flex gap-2"><button disabled={busy} className="or-button or-button-outline p-2" onClick={() => void rate(false)}>仍有疑问</button>
        <button disabled={busy} className="or-button or-button-primary p-2" onClick={() => void rate(true)}>已掌握</button></div>
      {error && <p role="alert">{error}</p>}
    </>}
  </div>;
}
