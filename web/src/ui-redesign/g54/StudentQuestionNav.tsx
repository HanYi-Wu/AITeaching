import type { StudentAnswerImage, StudentQuestionRecord } from "../../platform/auth";

interface StudentQuestionNavProps {
  flagged?: string[];
  questions: StudentQuestionRecord[];
  answers: Record<string, string>;
  imageAnswers: Record<string, StudentAnswerImage[]>;
}

export function StudentQuestionNav({
  flagged = [],
  questions,
  answers,
  imageAnswers,
}: StudentQuestionNavProps) {
  const unanswered = questions.findIndex(({ question_id: id }) =>
    !answers[id]?.trim() && !imageAnswers[id]?.length);
  const marked = new Set(flagged);
  const firstFlag = questions.findIndex(q => marked.has(q.question_id));
  return (
    <>
    {(unanswered >= 0 || firstFlag >= 0) && <div className="mb-1 flex flex-wrap gap-3 text-xs font-medium text-or-primary">
      {unanswered >= 0 && <a className="py-2 hover:underline" href={`#student-question-${unanswered+1}`}>跳到首个未答题 · 第 {unanswered+1} 题</a>}
      {firstFlag >= 0 && <a className="py-2 hover:underline" href={`#student-question-${firstFlag+1}`}>查看标记 · {marked.size} 题</a>}
    </div>}
    <nav
      className="or-g54-qnav-scroll mb-5 flex items-center gap-2 overflow-x-auto pb-2 pt-1 sm:flex-wrap sm:overflow-visible sm:pb-0"
      aria-label="答题导航"
    >
      {questions.map((question, index) => {
        const isAnswered =
          Boolean((answers[question.question_id] ?? "").trim()) ||
          (imageAnswers[question.question_id]?.length ?? 0) > 0;

        return (
          <a
            key={question.question_id}
            href={`#student-question-${index + 1}`}
            data-answered={isAnswered ? "true" : "false"}
            className={`or-g54-qnav-btn inline-flex h-9 min-w-9 shrink-0 items-center justify-center px-2.5 text-xs font-semibold transition-all ${
              isAnswered ? "font-bold" : ""
            }`}
          >
            {index + 1}
            {marked.has(question.question_id) && <span className="ml-1 text-amber-600" aria-label="已标记">★</span>}
          </a>
        );
      })}
    </nav>
    </>
  );
}
