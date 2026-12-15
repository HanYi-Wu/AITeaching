import { History, PauseCircle, PlayCircle, Trash2, Wifi } from "lucide-react";
import { memo, type ReactNode, useCallback, useEffect, useRef, useState } from "react";
import type { PaperPublicationRecord } from "../../../platform/auth";
import { publicationWindowLabel } from "./paperHelpers";
import { LiveMonitor } from "./LiveMonitor";
import { buildQuery, platformRequest } from "../../../platform/platformRequest";
import { G51Pill, G51EmptyState, G51Panel } from "../../../ui-redesign/g51/PaperUiComponents";

type Props = {
  onReview?: (id: string) => void;
  publishPanel: ReactNode;
  showPublishPanel?: boolean;
  showRecords?: boolean;
  publications: PaperPublicationRecord[];
  clock?: number;
  busy: string | null;
  onTogglePause: (publication: PaperPublicationRecord) => void | Promise<void>;
  onRevoke: (publication: PaperPublicationRecord) => void | Promise<void>;
};

type WindowLabel = ReturnType<typeof publicationWindowLabel>;
type BadgeVariant = "success" | "neutral" | "warning";

function publicationWindowVariant(label: WindowLabel): BadgeVariant {
  return label === "进行中" ? "success" : label === "已截止" ? "neutral" : "warning";
}

function labelsAt(publications: PaperPublicationRecord[], clock: number): Map<string, WindowLabel> {
  return new Map(publications.map((publication) => [publication.id, publicationWindowLabel(publication, clock)]));
}

function labelsEqual(left: Map<string, WindowLabel>, right: Map<string, WindowLabel>): boolean {
  if (left.size !== right.size) return false;
  for (const [id, label] of left) {
    if (right.get(id) !== label) return false;
  }
  return true;
}

const PublicationWindowBadge = memo(function PublicationWindowBadge({ label, variant }: {
  label: WindowLabel;
  variant: BadgeVariant;
}) {
  return <G51Pill variant={variant}>{label}</G51Pill>;
});

const PublicationCard = memo(function PublicationCard({
  onReview,
  publication,
  label,
  pauseBusy,
  revokeBusy,
  onTogglePause,
  onRevoke,
}: {
  onReview?: Props["onReview"];
  publication: PaperPublicationRecord;
  label: WindowLabel;
  pauseBusy: boolean;
  revokeBusy: boolean;
  onTogglePause: (publication: PaperPublicationRecord) => void;
  onRevoke: (publication: PaperPublicationRecord) => void;
}) {
  const [monitor, setMonitor] = useState(false);
  return (
    <article
      className="or-g51-static-card rounded-xl border border-[var(--or-outline)] bg-[color-mix(in_srgb,var(--or-page)_50%,transparent)] p-4 transition"
    >
      <div className="flex flex-wrap items-start justify-between gap-2.5">
        <h4 className="min-w-0 break-all text-sm font-semibold text-[var(--or-text)]">
          {publication.title}
        </h4>
        <PublicationWindowBadge label={label} variant={publicationWindowVariant(label)} />
      </div>
      <div className="mt-3 grid gap-2 text-xs sm:text-[13px] text-[var(--or-muted)] sm:grid-cols-2">
        <div className="break-all">
          {publication.recipient_scope === "student" ? "指定学生" : "班级"}：
          <span data-agent-identity={publication.recipient_scope === "student" ? "" : undefined}>{((publication.recipient_scope === "student" ? publication.student_names : publication.class_names) ?? []).join("、") || "-"}</span>
        </div>
        <div>
          提交进度：<span>{publication.submitted_count ?? 0}/{publication.attempt_count ?? 0}</span>
        </div>
        <div>允许切屏：{publication.max_screen_switches ?? 0} 次</div>
        <div>限时 {publication.time_limit_minutes ? `${publication.time_limit_minutes} 分钟` : "不限"}</div>
        <div className="break-all sm:col-span-2 text-[var(--or-muted)]">
          {publication.start_at || "未设置"} - {publication.end_at || "未设置"}
        </div>
      </div>
      <div className="mt-3.5 flex flex-wrap gap-2 border-t border-[color-mix(in_srgb,var(--or-outline)_70%,transparent)] pt-3">
        {publication.status !== "revoked" && <button className="or-g51-btn or-g51-btn-outline text-xs" type="button" aria-expanded={monitor}
          onClick={() => setMonitor(!monitor)}>{monitor ? "收起考情" : "实时考情"}</button>}
        <button
          type="button"
          aria-label={publication.status === "paused" ? "恢复收取提交" : "暂停收取提交"}
          disabled={pauseBusy || publication.status === "revoked" || publication.status === "closed"}
          onClick={() => onTogglePause(publication)}
          className="or-g51-btn or-g51-btn-outline text-xs py-1.5 px-3 flex-1 sm:flex-initial"
        >
          {publication.status === "paused" ? <PlayCircle className="h-3.5 w-3.5 mr-1" /> : <PauseCircle className="h-3.5 w-3.5 mr-1" />}
          {publication.status === "paused" ? "恢复收取提交" : "暂停收取提交"}
        </button>
        <button
          type="button"
          aria-label="撤回发布"
          disabled={revokeBusy || publication.status === "revoked"}
          onClick={() => onRevoke(publication)}
          className="or-g51-btn or-g51-btn-danger text-xs py-1.5 px-3 flex-1 sm:flex-initial"
        >
          <Trash2 className="h-3.5 w-3.5 mr-1" />
          取消发布
        </button>
      </div>
      {monitor && publication.status !== "revoked" && <LiveMonitor key={publication.id} publication={publication.id} onReview={onReview} />}
    </article>
  );
});

function PublicationRecords({ publications, clock, busy, onTogglePause, onRevoke, onReview }: Omit<Props, "publishPanel">) {
  const [internalClock, setInternalClock] = useState(() => Date.now());
  const now = clock ?? internalClock;
  const labels = labelsAt(publications, now);
  const labelsRef = useRef(labels);
  labelsRef.current = labels;
  const publicationsRef = useRef(publications);
  publicationsRef.current = publications;
  const onTogglePauseRef = useRef(onTogglePause);
  onTogglePauseRef.current = onTogglePause;
  const onRevokeRef = useRef(onRevoke);
  onRevokeRef.current = onRevoke;
  const dispatchTogglePause = useCallback((publication: PaperPublicationRecord) => onTogglePauseRef.current(publication), []);
  const dispatchRevoke = useCallback((publication: PaperPublicationRecord) => onRevokeRef.current(publication), []);

  useEffect(() => {
    if (clock !== undefined || publications.length === 0) return;

    const checkWindowLabels = () => {
      const currentTime = Date.now();
      const current = labelsAt(publicationsRef.current, currentTime);
      if (labelsEqual(labelsRef.current, current)) return;
      labelsRef.current = current;
      setInternalClock(currentTime);
    };
    const checkWhenVisible = () => {
      if (document.visibilityState === "visible") checkWindowLabels();
    };

    checkWindowLabels();
    const timer = window.setInterval(checkWindowLabels, 1000);
    document.addEventListener("visibilitychange", checkWhenVisible);
    window.addEventListener("focus", checkWhenVisible);
    window.addEventListener("pageshow", checkWhenVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", checkWhenVisible);
      window.removeEventListener("focus", checkWhenVisible);
      window.removeEventListener("pageshow", checkWhenVisible);
    };
  }, [clock, publications]);

  return (
    <div className="space-y-3.5">
      {publications.map((publication) => (
        <PublicationCard
          key={publication.id}
          publication={publication}
          label={labels.get(publication.id) ?? publicationWindowLabel(publication, now)}
          pauseBusy={busy === `pause:${publication.id}`}
          revokeBusy={busy === `revoke:${publication.id}`}
          onTogglePause={dispatchTogglePause}
          onRevoke={dispatchRevoke}
          onReview={onReview}
        />
      ))}
      {publications.length === 0 ? <G51EmptyState message="暂无发布记录" /> : null}
    </div>
  );
}

type Changes = {before: number; after: number; changes: {question_id: string; change: string; old: number|null; new:number|null}[]};
function VersionCompare({records}: {records: PaperPublicationRecord[]}) {
  const [changes, setChanges] = useState<Changes>();
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  return <details className="mb-3 rounded-lg border p-3 text-sm">
    <summary className="cursor-pointer font-medium">对比发布版本</summary>
    <form className="mt-2 grid gap-2" onChange={() => { setMessage(""); setChanges(undefined); }} onSubmit={async event => {
      event.preventDefault();
      const values = new FormData(event.currentTarget);
      setPending(true); setChanges(undefined); setMessage("");
      try {
        setChanges(await platformRequest<Changes>("/api/teacher/paper-comparison" +
          buildQuery({paper_id: records[0].paper_id, before:String(values.get("before")), after:String(values.get("after"))})));
      } catch (e) { setMessage(e instanceof Error ? e.message : "无法对比"); }
      finally { setPending(false); }
    }}>
      {["before", "after"].map((name,i) => <select key={name} disabled={pending} name={name} aria-label={i ? "新版" : "旧版"} defaultValue={records[1-i].id} className="or-g51-select w-full">
        {records.map((r,j) => <option key={r.id} value={r.id}>{j+1}. {r.title} · {r.created_at ? new Date(r.created_at).toLocaleString() : r.id}</option>)}
      </select>)}
      <button disabled={pending} className="or-g51-btn or-g51-btn-outline">{pending ? "对比中…" : "比较题目与分值"}</button>
    </form>
    {message && <p role="alert">{message}</p>}
    {changes && <div className="mt-2 max-h-60 overflow-auto text-xs"><p>{changes.before} 题 → {changes.after} 题 · {changes.changes.length} 处变化</p>
      {changes.changes.map(c => <p className="break-all border-t py-2" key={c.question_id}>{c.question_id} · {c.change} · {c.old ?? "—"} → {c.new ?? "—"} 分</p>)}</div>}
  </details>;
}

export function PaperPublishingSidebar({
  onReview,
  publishPanel,
  showPublishPanel = true,
  showRecords = true,
  publications,
  clock,
  busy,
  onTogglePause,
  onRevoke,
}: Props) {
  return (
    <section className="space-y-6">
      {showPublishPanel ? (
        <G51Panel title="发布试卷" icon={<Wifi className="h-5 w-5 text-[var(--or-on-container)]" />}>
          {publishPanel}
        </G51Panel>
      ) : null}

      {showRecords ? (
        <G51Panel title="发布记录" icon={<History className="h-5 w-5 text-[var(--or-on-container)]" />}>
          {publications.length > 1 && <VersionCompare key={publications.map(p => p.id).join(":")} records={publications} />}
          <PublicationRecords publications={publications} clock={clock} busy={busy} onTogglePause={onTogglePause} onRevoke={onRevoke} onReview={onReview} />
        </G51Panel>
      ) : null}
    </section>
  );
}
