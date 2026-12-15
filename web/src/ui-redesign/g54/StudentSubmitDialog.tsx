import { useEffect, useRef, useState } from "react";
import type { StudentExamController } from "../../pages/platform/student/useStudentExam";
import * as Dialog from "@radix-ui/react-dialog";
import { formatCountdown } from "../../pages/platform/student/useStudentExam";

interface StudentSubmitDialogProps {
  progress?: StudentExamController["submission"];
  open: boolean;
  onClose: () => void;
  onConfirm: () => void;
  submitting: boolean;
  answeredCount: number;
  questionCount: number;
  remainingSeconds: number | null;
  saveStatus: "saved" | "dirty" | "saving" | "error" | "restored";
}

export function SubmissionProgress({ data }: { data: NonNullable<StudentExamController["submission"]> }) {
  const [now, setNow] = useState(() => performance.now());
  useEffect(() => {
    const timer = window.setInterval(() => setNow(performance.now()), 250);
    return () => window.clearInterval(timer);
  }, []);
  const time = Math.max(0, now - data.since);
  const elapsed = Math.max(0, now - data.started);
  const count = data.images - data.remaining;
  const label = data.step === "prepare" ? "正在整理作答"
    : data.step === "sync" ? data.images ? `同步图片 · 已确认 ${count}/${data.images} 题` : "核对草稿版本"
    : data.step === "confirm" ? "正在保存并等待交卷回执" : "已收到交卷回执";
  const remaining = data.step === "sync" && count && data.remaining ? time * data.remaining / count
    : data.step === "confirm" && data.estimate ? data.estimate - time : null;
  const hint = remaining == null ? (data.step === "confirm" ? "近期样本不足，暂无法预计" : "正在估算") : remaining > 0
    ? `${data.step === "sync" ? "图片同步" : "回执"}预计还需约 ${Math.ceil(remaining / 1000)} 秒`
    : "已超过近期用时，仍在等待回执";
  return <div className="mt-4 rounded-2xl border border-[var(--or-outline)] p-4 text-sm">
    <div role="status" className="font-semibold">{label}</div>
    <progress className="my-2 h-2 w-full accent-[var(--or-primary)]" aria-label="交卷进度"
      max={data.images + 2} value={data.step === "done" ? data.images + 2 :
        data.step === "confirm" ? data.images + 1 : data.step === "sync" ? count : 0} />
    <div className="text-[var(--or-muted)]">已用 {(elapsed / 1000).toFixed(1)} 秒
      {data.step !== "done" && <> · {hint}<br />收到回执前请勿关闭页面。</>}</div>
  </div>;
}

export function StudentSubmitDialog({
  progress,
  open,
  onClose,
  onConfirm,
  submitting,
  answeredCount,
  questionCount,
  remainingSeconds,
  saveStatus,
}: StudentSubmitDialogProps) {
  const returnFocusRef = useRef<HTMLElement | null>(null);
  const unansweredCount = Math.max(0, questionCount - answeredCount);
  const draftStatusText =
    saveStatus === "dirty"
      ? "有未保存修改，将随提交一并保存"
      : saveStatus === "saving"
        ? "草稿正在保存，提交时会携带最新答案"
        : saveStatus === "error"
          ? "草稿保存失败，但提交时会携带当前答案"
          : saveStatus === "restored"
            ? "草稿已恢复，可安全提交"
            : "草稿已保存，可安全提交";

  const requestClose = () => {
    if (!submitting) onClose();
  };

  return (
    <Dialog.Root
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && !submitting) onClose();
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="or-g54-dialog-backdrop" />
        <Dialog.Content
          className="or-g54-dialog text-[var(--or-text)] outline-none"
          onOpenAutoFocus={() => {
            returnFocusRef.current = document.activeElement instanceof HTMLElement
              ? document.activeElement
              : null;
          }}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            if (returnFocusRef.current?.isConnected) returnFocusRef.current.focus();
          }}
          onEscapeKeyDown={(event) => {
            if (submitting) event.preventDefault();
          }}
          onPointerDownOutside={(event) => {
            if (submitting) event.preventDefault();
          }}
          onInteractOutside={(event) => {
            if (submitting) event.preventDefault();
          }}
        >
          <Dialog.Title className="text-xl font-semibold tracking-tight text-[var(--or-text)]">
            {submitting ? "正在交卷" : "提交前确认"}
          </Dialog.Title>
          <Dialog.Description className="mt-1 text-sm text-[var(--or-muted)]">
            {submitting ? "请等待服务器确认。" : "提交后不能撤回，请核对答题进度。"}
          </Dialog.Description>

          <div className="mt-5 grid grid-cols-2 gap-3">
            <div className="or-g54-status-success rounded-2xl p-4">
              <p className="text-xs font-medium">答题进度</p>
              <p className="mt-1 text-lg font-semibold">已答 {answeredCount} 题</p>
            </div>
            <div
              className={`rounded-2xl border p-4 ${
                unansweredCount > 0
                  ? "or-g54-status-warning"
                  : "border-[var(--or-outline)] bg-[color-mix(in_srgb,var(--or-page)_70%,transparent)]"
              }`}
            >
              <p
                className={`text-xs font-medium ${
                  unansweredCount > 0 ? "text-or-on-warning" : "text-[var(--or-muted)]"
                }`}
              >
                需要检查
              </p>
              <p
                className={`mt-1 text-lg font-semibold ${
                  unansweredCount > 0 ? "text-or-on-warning" : "text-[var(--or-text)]"
                }`}
              >
                未答 {unansweredCount} 题
              </p>
            </div>
          </div>

          {submitting && progress ? <SubmissionProgress data={progress} /> :
          <dl className="mt-4 space-y-2.5 rounded-2xl border border-[var(--or-outline)] bg-[color-mix(in_srgb,var(--or-page)_40%,transparent)] p-4 text-sm">
            <div className="flex items-center justify-between gap-3">
              <dt className="text-[var(--or-muted)]">草稿状态</dt>
              <dd className="text-right font-medium text-[var(--or-text)]">{draftStatusText}</dd>
            </div>
            <div className="flex items-center justify-between gap-3">
              <dt className="text-[var(--or-muted)]">剩余时间</dt>
              <dd className="font-mono font-medium text-[var(--or-text)]">
                {formatCountdown(remainingSeconds)}
              </dd>
            </div>
          </dl>}

          {!submitting && unansweredCount > 0 ? (
            <p className="mt-4 text-sm font-medium text-or-warning">
              还有未答题，建议返回检查后再提交。
            </p>
          ) : null}

          <div className="mt-6 flex flex-col-reverse gap-2.5 sm:flex-row sm:justify-end">
            <button
              type="button"
              onClick={requestClose}
              disabled={submitting}
              className="w-full sm:w-auto min-h-[44px] rounded-xl border border-[var(--or-outline)] bg-[var(--or-card)] px-4 py-2.5 text-sm font-semibold text-[var(--or-muted)] hover:bg-[var(--or-page)] disabled:opacity-50 transition-colors"
            >
              继续检查
            </button>
            <button
              type="button"
              disabled={submitting}
              onClick={() => {
                if (submitting) return;
                onClose();
                onConfirm();
              }}
              className="w-full sm:w-auto min-h-[44px] rounded-xl bg-[var(--or-primary)] px-5 py-2.5 text-sm font-semibold text-[var(--or-on-primary)] hover:bg-[var(--or-primary)] disabled:opacity-60 transition-colors"
            >
              确认提交
            </button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
