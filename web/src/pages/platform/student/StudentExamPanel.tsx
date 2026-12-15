import { memo, useEffect, useMemo, useState } from "react";
import { ExamImageContext, examImageCache } from "../../../components/ResourceImage";
import { platformRequest } from "../../../platform/platformRequest";
import type { StudentAnswerImage, StudentQuestionRecord } from "../../../platform/auth";
import { Save, Send } from "lucide-react";
import { formatSubjectLabel } from "../../../lib/subjectLabels";
import { PlatformShell } from "../PlatformShell";
import { QuestionAnswer } from "./StudentPanels";
import { type StudentExamController } from "./useStudentExam";
import { StudentExamHeader } from "../../../ui-redesign/g54/StudentExamHeader";
import { StudentQuestionNav } from "../../../ui-redesign/g54/StudentQuestionNav";
import { StudentSubmitDialog } from "../../../ui-redesign/g54/StudentSubmitDialog";
import "../../../ui-redesign/g54/g54.css";

const EMPTY_IMAGES: StudentAnswerImage[] = [];

const ExamQuestion = memo(function ExamQuestion({
  question,
  anchorId,
  value,
  imageMode,
  images,
  setAnswer,
  setQuestionImages,
  onFileDialogOpen,
  onFileDialogClose,
}: {
  question: StudentQuestionRecord;
  anchorId: string;
  value: string;
  imageMode: boolean;
  images: StudentAnswerImage[];
  setAnswer: (questionId: string, value: string) => void;
  setQuestionImages: (questionId: string, files: FileList | null) => Promise<void>;
  onFileDialogOpen: () => void;
  onFileDialogClose: () => void;
}) {
  return (
    <QuestionAnswer
      question={question}
      anchorId={anchorId}
      value={value}
      onChange={(value) => setAnswer(question.question_id, value)}
      imageMode={imageMode}
      images={images}
      onImagesChange={(files) => void setQuestionImages(question.question_id, files)}
      onFileDialogOpen={onFileDialogOpen}
      onFileDialogClose={onFileDialogClose}
    />
  );
});

export function StudentExamPanel({
  controller,
  userName,
  message,
}: {
  controller: StudentExamController;
  userName: string;
  message: string | null;
}) {
  const exam = controller;
  const [flagged, setFlagged] = useState<string[]>([]);
  useEffect(() => setFlagged([]), [controller.activeAttempt?.id]);
  useEffect(() => {
    const attempt = controller.activeAttempt;
    if (attempt?.status !== "in_progress") return;
    const controllerStop = new AbortController();
    let timer = 0;
    let failures = 0;
    let pending = false;
    const ping = async () => {
      if (pending || controllerStop.signal.aborted) return;
      clearTimeout(timer);
      pending = true;
      const timeout = new AbortController();
      const cancel = () => timeout.abort();
      controllerStop.signal.addEventListener("abort", cancel);
      const limit = window.setTimeout(cancel, 8000);
      try {
        if (navigator.onLine !== false) {
          const reply = await platformRequest<{ submit_estimate_ms?: number | null }>(
            "/api/student/attempts/" + encodeURIComponent(attempt.id) + "/heartbeat",
            {method: "POST", signal: timeout.signal});
          if (!controllerStop.signal.aborted && reply?.submit_estimate_ms !== undefined)
            controller.refreshEstimate(attempt.id, reply.submit_estimate_ms);
        }
        failures = 0;
      } catch { failures++; }
      finally {
        pending = false;
        clearTimeout(limit);
        controllerStop.signal.removeEventListener("abort", cancel);
        if (!controllerStop.signal.aborted) {
          const delay = failures ? Math.min(40_000, 5000 * 2 ** failures) : 22_000;
          timer = window.setTimeout(ping, delay + Math.random() * 5000);
        }
      }
    };
    void ping();
    window.addEventListener("online", ping);
    return () => { controllerStop.abort(); clearTimeout(timer); window.removeEventListener("online", ping); };
  }, [controller.activeAttempt?.id, controller.activeAttempt?.status, controller.refreshEstimate]);
  const {
    activeAttempt,
    questions,
    answers,
    imageAnswers,
    remainingSeconds,
    saveStatus,
    answeredCount,
    submitReviewOpen,
    submitting,
    textConflicts,
    textDraftIssue,
    localTextRestored,
    imageDraftIssue,
    imageDraftStored,
    localImagesRestored,
    imageConflicts,
  } = exam;

  const images = useMemo(() => examImageCache(), [activeAttempt?.id, activeAttempt?.snapshot_version, activeAttempt?.project_scope]);
  if (!activeAttempt) return null;

  return (
    <PlatformShell
      roleLabel="学生端"
      title={activeAttempt.title}
      subtitle={`${formatSubjectLabel(activeAttempt.subject, "未分科")} · ${questions.length} 题`}
      userName={userName}
      compactMobile
      hideLogout
    >
      <section className="mx-auto w-full max-w-4xl rounded-2xl border border-[color-mix(in_srgb,var(--or-outline)_90%,transparent)] bg-[var(--or-card)] p-5 shadow-sm sm:p-7">
        <StudentExamHeader
          title={activeAttempt.title}
          subject={formatSubjectLabel(activeAttempt.subject)}
          questionCount={questions.length}
          answeredCount={answeredCount}
          remainingSeconds={remainingSeconds}
          saveStatus={saveStatus}
          localTextRestored={localTextRestored}
          localImagesRestored={localImagesRestored}
          hasTextConflicts={Object.keys(textConflicts).length > 0}
          onRecoverTextConflicts={exam.recoverConflictingText}
          textDraftIssue={textDraftIssue}
          hasImageConflicts={Object.keys(imageConflicts).length > 0}
          onRecoverImageConflicts={exam.recoverConflictingImages}
          imageDraftIssue={imageDraftIssue}
          imageDraftStored={imageDraftStored}
        />

        {remainingSeconds === 0 ? <p role="status" className="my-3 text-sm text-or-error">已到收卷时间，按服务器已保存的答案结算。正在尝试确认交卷结果，断网时请保留此页面。</p>
          : <p className="my-2 text-xs text-or-muted" role="status">
            {exam.lastSync ? "上次同步 " + new Date(exam.lastSync).toLocaleTimeString() : ""}
            {saveStatus === "error" ? " 同步失败，联网后自动重试。" : ""}
          </p>}
        <StudentQuestionNav
          flagged={flagged}
          questions={questions}
          answers={answers}
          imageAnswers={imageAnswers}
        />

        {exam.versionConflict ? <p role="alert" className="mb-4 rounded-xl border p-3 text-sm text-or-error">
          其他页面已更新答卷，自动同步已暂停。请保留本页未同步内容，再重新打开试卷核对。
        </p> : exam.uploadCount > 0 && <p role="status" className="mb-3 text-sm text-or-muted">
          {saveStatus === "error" ? "上传中断，联网后重试" : "正在同步图片"} · 剩余 {exam.uploadCount} 题，确认完成前请勿关闭页面
        </p>}
        <ExamImageContext.Provider value={images}>
        <fieldset data-defer-question-images="" className="min-w-0 space-y-5" disabled={remainingSeconds === 0 || submitting}>
          {questions.map((question, index) => (
            <div key={question.question_id}>
            <button type="button" aria-pressed={flagged.includes(question.question_id)}
              className="mb-1 rounded-lg border px-2 py-1 text-xs text-or-muted"
              onClick={() => setFlagged(ids => ids.includes(question.question_id) ? ids.filter(id => id !== question.question_id) : [...ids, question.question_id])}>
              {flagged.includes(question.question_id) ? "★ 取消标记" : "☆ 标记疑问"} · 第 {index+1} 题
            </button>
            <ExamQuestion
              anchorId={`student-question-${index + 1}`}
              question={question}
              value={answers[question.question_id] ?? ""}
              setAnswer={exam.setAnswer}
              imageMode={
                activeAttempt.submission_mode === "image_manual" ||
                activeAttempt.submission_mode === "image_ai"
              }
              images={imageAnswers[question.question_id] ?? EMPTY_IMAGES}
              setQuestionImages={exam.setQuestionImages}
              onFileDialogOpen={exam.onFileDialogOpen}
              onFileDialogClose={exam.onFileDialogClose}
            />
            </div>
          ))}
        </fieldset>
        </ExamImageContext.Provider>

        <div className="mt-7 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-end border-t border-[var(--or-outline)] pt-5">
          <button
            type="button"
            data-testid="student-save-draft"
            disabled={saveStatus === "saving" || submitting || remainingSeconds === 0 || exam.versionConflict}
            onClick={() => void exam.saveActiveDraft()}
            className="inline-flex w-full items-center justify-center gap-2 rounded-xl border border-[var(--or-outline)] bg-[var(--or-card)] px-5 py-2.5 text-sm font-semibold text-[var(--or-text)] hover:bg-[var(--or-page)] disabled:opacity-60 transition-colors sm:w-auto"
          >
            <Save className="h-4 w-4" />
            保存草稿
          </button>
          <button
            type="button"
            data-testid="student-submit-attempt"
            disabled={submitting || exam.versionConflict}
            onClick={() => exam.setSubmitReviewOpen(true)}
            className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-[var(--or-primary)] px-6 py-2.5 text-sm font-semibold text-[var(--or-on-primary)] hover:bg-[var(--or-primary)] disabled:opacity-60 transition-colors sm:w-auto"
          >
            <Send className="h-4 w-4" />
            提交试卷
          </button>
        </div>

        {message ? (
          <div className="mt-4 rounded-xl border border-[var(--or-outline)] bg-[var(--or-page)] px-4 py-3 text-sm text-[var(--or-muted)]">
            {message}
          </div>
        ) : null}
      </section>

      <StudentSubmitDialog
        open={submitReviewOpen || submitting}
        progress={exam.submission}
        onClose={() => exam.setSubmitReviewOpen(false)}
        onConfirm={() => void exam.submitActiveAttempt()}
        submitting={submitting}
        answeredCount={answeredCount}
        questionCount={questions.length}
        remainingSeconds={remainingSeconds}
        saveStatus={saveStatus}
      />
    </PlatformShell>
  );
}
