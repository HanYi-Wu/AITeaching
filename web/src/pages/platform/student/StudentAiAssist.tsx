import { useEffect, useState, type FormEvent, type ReactNode } from "react";
import { Lightbulb, MessageCircleQuestion, RefreshCw, Sparkles, Target } from "lucide-react";
import { ContentWithPrimeBrush as KatexText } from "../../../components/ContentWithPrimeBrush";
import type { StudentResultRecord } from "../../../platform/auth";
import {
  fetchStudentAiStatus,
  studentAi,
  type MistakeRef,
  type StudentAiExplainResponse,
  type StudentAiFollowupTurn,
  type StudentAiStatus,
  type StudentAiVariant,
  type StudentAiVariantCheck,
} from "../../../platform/studentAiApi";

const OBJECTIVE = new Set(["single_choice", "multiple_choice", "choice", "judge"]);

function errorText(error: unknown, fallback = "AI 暂时不可用，请稍后重试"): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

/** 判断已公布成绩的答卷是否存在错题/失分（兼容刚交卷回执与摘要/详情记录）。 */
export function resultHasMistakes(
  result: Pick<StudentResultRecord, "show_results" | "score" | "max_score" | "score_percent" | "analysis" | "answers">,
): boolean {
  if (!result.show_results) return false;
  if (typeof result.analysis?.wrong_count === "number") return result.analysis.wrong_count > 0;
  if (result.answers?.length) return result.answers.some((answer) => answer.is_correct === false);
  if (result.score != null && result.max_score != null && Number(result.max_score) > 0) {
    return Number(result.score) < Number(result.max_score);
  }
  return result.score_percent != null && Number(result.score_percent) < 100;
}

/** 学校/平台 AI 开关与「答题中禁用」由服务端判定；关闭时所有 AI 入口都不渲染。 */
export function useStudentAiStatus(skip = false): StudentAiStatus | null {
  const [status, setStatus] = useState<StudentAiStatus | null>(null);
  const [epoch, setEpoch] = useState(0);
  useEffect(() => {
    if (skip) return;
    return studentAi.subscribeStatus?.(() => setEpoch((value) => value + 1));
  }, [skip]);
  useEffect(() => {
    if (skip) return;
    let disposed = false;
    Promise.resolve()
      .then(() => fetchStudentAiStatus())
      .then((value) => { if (!disposed) setStatus(value?.enabled !== undefined ? value : null); })
      .catch(() => { if (!disposed) setStatus(null); });
    return () => { disposed = true; };
  }, [skip, epoch]);
  return status;
}

function AiButton({ children, onClick, disabled, testId, variant = "outline" }: {
  children: ReactNode; onClick: () => void; disabled?: boolean; testId?: string; variant?: "outline" | "primary";
}) {
  return (
    <button
      type="button"
      data-testid={testId}
      disabled={disabled}
      onClick={onClick}
      className={`inline-flex items-center gap-1.5 rounded-xl border px-3 py-1.5 text-xs font-semibold transition-colors disabled:cursor-not-allowed disabled:opacity-50 ${
        variant === "primary"
          ? "border-transparent bg-[var(--or-primary)] text-[var(--or-on-primary)]"
          : "border-[var(--or-outline)] bg-[var(--or-card)] text-[var(--or-text)] hover:bg-[var(--or-page)]"
      }`}
    >
      {children}
    </button>
  );
}

function AiError({ message }: { message: string }) {
  return message ? <p role="alert" className="text-xs text-[var(--or-on-error)]">{message}</p> : null;
}

const cardClass =
  "rounded-xl border border-[color-mix(in_srgb,var(--or-primary)_35%,var(--or-outline))] bg-[color-mix(in_srgb,var(--or-primary-container)_45%,transparent)] p-3.5 text-sm text-[var(--or-text)]";

/** 错题旁的 AI 辅助：AI 解析 → 简单追问（限轮数）→ 练一道同类题。 */
export function MistakeAiPanel({ attemptId, questionId, questionType, status: given }: {
  attemptId: string; questionId: string; questionType?: string | null; status?: StudentAiStatus | null;
}) {
  const own = useStudentAiStatus(given !== undefined);
  const status = given === undefined ? own : given;
  const ref: MistakeRef = { attempt_id: attemptId, question_id: questionId };
  const [explain, setExplain] = useState<StudentAiExplainResponse | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [showVariant, setShowVariant] = useState(false);
  if (!status?.enabled) return null;

  async function loadExplain() {
    setBusy("explain"); setError("");
    try { setExplain(await studentAi.explain(ref)); }
    catch (e) { setError(errorText(e)); }
    finally { setBusy(""); }
  }

  return (
    <div className="mt-3.5 space-y-3" data-testid={`student-ai-panel-${questionId}`}>
      <div className="flex flex-wrap items-center gap-2">
        {!explain && (
          <AiButton testId="student-ai-explain" disabled={busy === "explain"} onClick={() => void loadExplain()}>
            <Sparkles className="h-3.5 w-3.5" />{busy === "explain" ? "AI 解析中…" : "AI 解析"}
          </AiButton>
        )}
        {!showVariant && (
          <AiButton testId="student-ai-variant" onClick={() => setShowVariant(true)}>
            <Target className="h-3.5 w-3.5" />练一道同类题
          </AiButton>
        )}
      </div>
      <AiError message={error} />
      {explain && (
        <ExplanationCard
          refKey={ref}
          data={explain}
          objective={OBJECTIVE.has(String(questionType || ""))}
          maxChars={status.max_followup_chars}
          maxTurns={status.max_followup_turns}
        />
      )}
      {showVariant && <VariantPractice refKey={ref} />}
    </div>
  );
}

function ExplanationCard({ refKey, data, objective, maxChars, maxTurns }: {
  refKey: MistakeRef; data: StudentAiExplainResponse; objective: boolean; maxChars: number; maxTurns: number;
}) {
  const { explanation } = data;
  const [turns, setTurns] = useState<StudentAiFollowupTurn[]>(data.followups);
  const [remaining, setRemaining] = useState(data.followup_remaining);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const quick = objective
    ? ["为什么不选这个选项？", "能再讲白一点吗？", "这类题有什么技巧？"]
    : ["我漏掉的得分点怎么写？", "能再讲白一点吗？", "答题时要注意什么？"];

  async function ask(message: string) {
    const text = message.trim();
    if (!text || busy || remaining <= 0) return;
    setBusy(true); setError("");
    try {
      const reply = await studentAi.followup(refKey, text);
      setTurns(reply.followups);
      setRemaining(reply.followup_remaining);
      setDraft("");
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(false); }
  }

  return (
    <section className={cardClass} aria-label="AI 解析" data-testid="student-ai-explanation">
      <p className="flex items-center gap-1.5 text-xs font-semibold text-[var(--or-on-container)]"><Sparkles className="h-3.5 w-3.5" />AI 解析</p>
      <div className="mt-2 space-y-2">
        <div className="flex gap-1.5"><b className="shrink-0">正确答案：</b><KatexText text={explanation.answer} className="min-w-0" /></div>
        {explanation.missed_points.length > 0 && (
          <div>
            <b>漏掉的得分点：</b>
            <ul className="mt-1 list-disc space-y-0.5 pl-5">
              {explanation.missed_points.map((point, i) => <li key={i}><KatexText text={point} className="inline" /></li>)}
            </ul>
          </div>
        )}
        <div>
          <b>解题思路：</b>
          <ol className="mt-1 list-decimal space-y-0.5 pl-5">
            {explanation.steps.map((step, i) => <li key={i}><KatexText text={step} className="inline" /></li>)}
          </ol>
        </div>
        {explanation.pitfall && (
          <div className="flex gap-1.5 text-[var(--or-on-warning)]"><b className="shrink-0">易错点：</b><KatexText text={explanation.pitfall} className="min-w-0" /></div>
        )}
      </div>

      <div className="mt-3 border-t border-[var(--or-outline)] pt-3" aria-label="追问这道题">
        {turns.map((turn) => (
          <div key={turn.turn} className="mb-2 space-y-1 text-xs">
            <p className="font-semibold text-[var(--or-muted)]">问：{turn.question}</p>
            <KatexText text={turn.answer} className="rounded-lg bg-[var(--or-card)] p-2" />
          </div>
        ))}
        {remaining > 0 ? (
          <>
            <div className="flex flex-wrap gap-1.5">
              {quick.map((label) => (
                <button key={label} type="button" disabled={busy}
                  className="rounded-full border border-[var(--or-outline)] bg-[var(--or-card)] px-2.5 py-1 text-xs text-[var(--or-muted)] hover:text-[var(--or-text)] disabled:opacity-50"
                  onClick={() => void ask(label)}>{label}</button>
              ))}
            </div>
            <form className="mt-2 flex gap-2" onSubmit={(event: FormEvent) => { event.preventDefault(); void ask(draft); }}>
              <input
                aria-label="追问这道题"
                maxLength={maxChars}
                value={draft}
                disabled={busy}
                onChange={(event) => setDraft(event.target.value)}
                placeholder={`只能追问这道题（还剩 ${remaining}/${maxTurns} 次）`}
                className="min-w-0 flex-1 rounded-lg border border-[var(--or-outline)] bg-[var(--or-card)] px-2.5 py-1.5 text-xs"
              />
              <AiButton variant="primary" disabled={busy || !draft.trim()} onClick={() => void ask(draft)}>
                <MessageCircleQuestion className="h-3.5 w-3.5" />{busy ? "思考中…" : "追问"}
              </AiButton>
            </form>
          </>
        ) : (
          <p className="text-xs text-[var(--or-muted)]">这道题的追问次数已用完，试试「练一道同类题」巩固一下。</p>
        )}
        <AiError message={error} />
      </div>
    </section>
  );
}

function VariantPractice({ refKey }: { refKey: MistakeRef }) {
  const [variant, setVariant] = useState<StudentAiVariant | null>(null);
  const [answer, setAnswer] = useState("");
  const [checked, setChecked] = useState<StudentAiVariantCheck | null>(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");

  async function load(fresh: boolean) {
    setBusy("load"); setError("");
    try {
      const next = await studentAi.variant(refKey, fresh);
      setVariant(next);
      setChecked(next.checked ?? null);
      setAnswer(next.checked?.student_answer ?? "");
    } catch (e) { setError(errorText(e)); }
    finally { setBusy(""); }
  }

  useEffect(() => { void load(false); }, [refKey.attempt_id, refKey.question_id]);

  async function submit() {
    if (!variant || !answer.trim()) return;
    setBusy("check"); setError("");
    try { setChecked(await studentAi.checkVariant(variant.variant_id, answer)); }
    catch (e) { setError(errorText(e)); }
    finally { setBusy(""); }
  }

  const question = variant?.question;
  const options = question?.options ? Object.entries(question.options) : [];
  const multiple = question?.type === "multiple_choice";
  const displayCheckedAnswer = checked
    ? question?.type === "judge" && question.options?.[checked.answer]
      ? `${checked.answer}（${question.options[checked.answer]}）`
      : checked.answer
    : "";

  return (
    <section className={cardClass} aria-label="同类题练习" data-testid="student-ai-variant-card">
      <p className="flex flex-wrap items-center justify-between gap-2 text-xs font-semibold text-[var(--or-on-container)]">
        <span className="flex items-center gap-1.5"><Target className="h-3.5 w-3.5" />同类题练习</span>
        <span className="font-normal text-[var(--or-muted)]">仅自主练习，不计入成绩</span>
      </p>
      {busy === "load" && <p role="status" className="mt-2 text-xs text-[var(--or-muted)]">AI 正在出题…</p>}
      <AiError message={error} />
      {!question && busy !== "load" && error && (
        <div className="mt-2">
          <AiButton testId="student-ai-variant-retry" onClick={() => void load(false)}>
            <RefreshCw className="h-3.5 w-3.5" />重试出题
          </AiButton>
        </div>
      )}
      {question && busy !== "load" && (
        <div className="mt-2 space-y-2.5">
          <KatexText text={question.content} className="font-medium" />
          {options.length > 0 ? (
            <div className="grid gap-1.5 sm:grid-cols-2">
              {options.map(([key, text]) => {
                const selected = multiple ? answer.includes(key) : answer === key;
                return (
                  <label key={key} className={`flex cursor-pointer items-center gap-2 rounded-lg border p-2 text-sm ${selected ? "border-[var(--or-primary)] bg-[var(--or-card)]" : "border-[var(--or-outline)]"}`}>
                    <input
                      type={multiple ? "checkbox" : "radio"}
                      name={`variant-${variant!.variant_id}`}
                      checked={selected}
                      disabled={!!checked}
                      aria-label={`${key}. ${text}`}
                      onChange={() => {
                        if (!multiple) { setAnswer(key); return; }
                        const keys = options.map(([k]) => k);
                        const set = new Set(keys.filter((k) => answer.includes(k)));
                        if (set.has(key)) set.delete(key); else set.add(key);
                        setAnswer(keys.filter((k) => set.has(k)).join(""));
                      }}
                    />
                    <b>{key}.</b><KatexText text={text} className="min-w-0" />
                  </label>
                );
              })}
            </div>
          ) : (
            <input
              aria-label="同类题作答"
              value={answer}
              disabled={!!checked}
              maxLength={200}
              onChange={(event) => setAnswer(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  event.preventDefault();
                  void submit();
                }
              }}
              placeholder="填写你的答案"
              className="w-full rounded-lg border border-[var(--or-outline)] bg-[var(--or-card)] px-2.5 py-1.5 text-sm"
            />
          )}
          {!checked ? (
            <AiButton variant="primary" disabled={!answer.trim() || busy === "check"} onClick={() => void submit()}>
              {busy === "check" ? "判题中…" : "提交答案"}
            </AiButton>
          ) : (
            <div
              role="status"
              className={`rounded-lg border p-2.5 text-xs ${checked.correct
                ? "border-[var(--or-success)] bg-[var(--or-success-container)] text-[var(--or-on-success)]"
                : "border-[var(--or-error)] bg-[var(--or-error-container)] text-[var(--or-on-error)]"}`}
            >
              <p className="font-semibold">{checked.correct ? "✓ 回答正确" : "✗ 回答错误"}{checked.feedback ? ` · ${checked.feedback}` : ""}</p>
              <div className="mt-1 flex gap-1"><span className="shrink-0">参考答案：</span><KatexText text={displayCheckedAnswer} className="min-w-0" /></div>
              {checked.explanation && <KatexText text={checked.explanation} className="mt-1" />}
            </div>
          )}
          {checked && variant && variant.remaining > 0 && (
            <AiButton onClick={() => void load(true)} disabled={!!busy}>
              <RefreshCw className="h-3.5 w-3.5" />再来一道（还剩 {variant.remaining} 道）
            </AiButton>
          )}
        </div>
      )}
    </section>
  );
}

/** 错题本：对照答案前的思路提示，只给切入点不剧透。 */
export function MistakeHintButton({ attemptId, questionId, status: given }: {
  attemptId: string; questionId: string; status?: StudentAiStatus | null;
}) {
  const own = useStudentAiStatus(given !== undefined);
  const status = given === undefined ? own : given;
  const [hint, setHint] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  if (!status?.enabled) return null;
  if (hint) {
    return (
      <div className={`${cardClass} w-full`} data-testid="student-ai-hint">
        <p className="flex items-center gap-1.5 text-xs font-semibold text-[var(--or-on-container)]"><Lightbulb className="h-3.5 w-3.5" />思路提示（不含答案）</p>
        <KatexText text={hint} className="mt-1" />
      </div>
    );
  }
  return (
    <>
      <AiButton testId="student-ai-hint-button" disabled={busy} onClick={async () => {
        setBusy(true); setError("");
        try { setHint((await studentAi.hint({ attempt_id: attemptId, question_id: questionId })).hint); }
        catch (e) { setError(errorText(e)); }
        finally { setBusy(false); }
      }}>
        <Lightbulb className="h-3.5 w-3.5" />{busy ? "想一想…" : "给个提示"}
      </AiButton>
      <AiError message={error} />
    </>
  );
}

/** 成绩分析区：有错题时生成不超过 3 行的薄弱点复盘。 */
export function AiWeakSummary({ attemptId, wrongCount, hasMistakes, status: given }: {
  attemptId: string; wrongCount?: number | null; hasMistakes?: boolean; status?: StudentAiStatus | null;
}) {
  const own = useStudentAiStatus(given !== undefined);
  const status = given === undefined ? own : given;
  const [lines, setLines] = useState<string[] | null>(() => studentAi.getCachedSummary?.(attemptId)?.lines ?? null);
  const [noMistakes, setNoMistakes] = useState(() => Boolean(studentAi.getCachedSummary?.(attemptId)?.no_mistakes));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const cached = studentAi.getCachedSummary?.(attemptId);
    setLines(cached?.lines ?? null);
    setNoMistakes(Boolean(cached?.no_mistakes));
    setError("");
  }, [attemptId]);
  const eligible = hasMistakes ?? Boolean(wrongCount);
  if (!status?.enabled || !eligible || noMistakes) return null;
  return (
    <div className="mt-3" data-testid="student-ai-summary">
      {lines && lines.length > 0 ? (
        <div className={cardClass}>
          <p className="flex items-center gap-1.5 text-xs font-semibold text-[var(--or-on-container)]"><Sparkles className="h-3.5 w-3.5" />AI 薄弱点复盘</p>
          <ul className="mt-1.5 space-y-1 text-sm">
            {lines.map((line, i) => <li key={i}><KatexText text={line} className="inline" /></li>)}
          </ul>
        </div>
      ) : (
        <AiButton testId="student-ai-summary-button" disabled={busy} onClick={async () => {
          setBusy(true); setError("");
          try {
            const reply = await studentAi.summary(attemptId);
            if (reply.no_mistakes) setNoMistakes(true);
            else setLines(reply.lines);
          } catch (e) { setError(errorText(e)); }
          finally { setBusy(false); }
        }}>
          <Sparkles className="h-3.5 w-3.5" />{busy ? "AI 复盘中…" : "AI 薄弱点复盘"}
        </AiButton>
      )}
      <AiError message={error} />
    </div>
  );
}
