import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { AiWeakSummary, MistakeAiPanel, resultHasMistakes } from "./StudentAiAssist";
import { studentAi } from "../../../platform/studentAiApi";

vi.mock("../../../platform/studentAiApi", () => ({
  fetchStudentAiStatus: vi.fn(),
  resetStudentAiStatusCache: vi.fn(),
  studentAi: { hint: vi.fn(), explain: vi.fn(), followup: vi.fn(), variant: vi.fn(), checkVariant: vi.fn(), summary: vi.fn() },
}));
vi.mock("../../../components/ContentWithPrimeBrush", () => ({ ContentWithPrimeBrush: ({text}:{text:string}) => <span>{text}</span> }));

const enabled = { enabled: true, code: "ok", reason: null, max_followup_turns: 3, max_followup_chars: 80, max_variants: 3 };

beforeEach(() => vi.clearAllMocks());

it("renders nothing while AI is disabled or the exam is still running", () => {
  const { container } = render(<>
    <MistakeAiPanel attemptId="t1" questionId="q1" status={{ ...enabled, enabled: false, code: "exam_in_progress", reason: "作答中" }} />
    <AiWeakSummary attemptId="t1" wrongCount={2} status={null} />
  </>);
  expect(container).toBeEmptyDOMElement();
});

it("renders missed scoring points for subjective mistakes and caps follow-ups", async () => {
  vi.mocked(studentAi.explain).mockResolvedValueOnce({
    explanation: {
      answer: "公差 d = 3",
      missed_points: ["漏写了相邻两项做差的过程", "未写出最终公差数值"],
      steps: ["先算 5 - 2 = 3", "验证 8 - 5 = 3"],
      pitfall: "别把首项当成公差",
    },
    cached: false,
    followups: [],
    followup_remaining: 1,
  });
  vi.mocked(studentAi.followup).mockResolvedValueOnce({
    answer: "把 a2 - a1 = 5 - 2 = 3 这一行补上就能拿到步骤分。",
    turn: 3,
    followup_remaining: 0,
    followups: [{ turn: 3, question: "我漏掉的得分点怎么写？", answer: "把 a2 - a1 = 5 - 2 = 3 这一行补上就能拿到步骤分。" }],
  });
  render(<MistakeAiPanel attemptId="t1" questionId="short_01" questionType="short_answer" status={enabled} />);
  await userEvent.click(screen.getByText("AI 解析"));
  expect(await screen.findByText("漏写了相邻两项做差的过程")).toBeInTheDocument();
  expect(screen.getByText("未写出最终公差数值")).toBeInTheDocument();
  await userEvent.click(screen.getByText("我漏掉的得分点怎么写？"));
  expect(await screen.findByText(/这一行补上就能拿到步骤分/)).toBeInTheDocument();
  expect(screen.getByText(/追问次数已用完/)).toBeInTheDocument();
});

it("lets the student practise a similar question that is judged instantly and never scored", async () => {
  vi.mocked(studentAi.variant).mockResolvedValueOnce({
    variant_id: "v".repeat(64), slot: 0, remaining: 2, practice_only: true,
    question: { type: "single_choice", content: "3+3=?", options: { A: "5", B: "6" } },
  });
  vi.mocked(studentAi.checkVariant).mockResolvedValueOnce({
    correct: true, student_answer: "B", answer: "B", explanation: "3+3=6", feedback: "答对了！",
  });
  render(<MistakeAiPanel attemptId="t1" questionId="q1" questionType="single_choice" status={enabled} />);
  await userEvent.click(screen.getByText("练一道同类题"));
  expect(await screen.findByText("3+3=?")).toBeInTheDocument();
  expect(screen.getByText("仅自主练习，不计入成绩")).toBeInTheDocument();
  await userEvent.click(screen.getByLabelText("B. 6"));
  await userEvent.click(screen.getByText("提交答案"));
  expect(await screen.findByText(/回答正确/)).toBeInTheDocument();
  expect(studentAi.checkVariant).toHaveBeenCalledWith("v".repeat(64), "B");
  expect(screen.getByText("再来一道（还剩 2 道）")).toBeInTheDocument();
});

it("offers a retry button when initial variant loading fails and recovers on retry", async () => {
  vi.mocked(studentAi.variant)
    .mockRejectedValueOnce(new Error("AI 响应超时，请稍后重试"))
    .mockResolvedValueOnce({
      variant_id: "r".repeat(64), slot: 0, remaining: 2, practice_only: true,
      question: { type: "single_choice", content: "4+4=?", options: { A: "7", B: "8" } },
    });
  render(<MistakeAiPanel attemptId="t1" questionId="q1" questionType="single_choice" status={enabled} />);
  await userEvent.click(screen.getByText("练一道同类题"));
  expect(await screen.findByText("AI 响应超时，请稍后重试")).toBeInTheDocument();
  await userEvent.click(screen.getByTestId("student-ai-variant-retry"));
  expect(await screen.findByText("4+4=?")).toBeInTheDocument();
  expect(studentAi.variant).toHaveBeenCalledTimes(2);
});

it("shows a short weak-point summary only when the paper has mistakes", async () => {
  vi.mocked(studentAi.summary).mockResolvedValueOnce({ lines: ["丢分在计算", "粗心", "先练口算"], no_mistakes: false, cached: false });
  const { rerender } = render(<AiWeakSummary attemptId="t1" hasMistakes={false} status={enabled} />);
  expect(screen.queryByText("AI 薄弱点复盘")).toBeNull();
  rerender(<AiWeakSummary attemptId="t1" hasMistakes status={enabled} />);
  await userEvent.click(screen.getByText("AI 薄弱点复盘"));
  expect(await screen.findByText("先练口算")).toBeInTheDocument();
  expect(studentAi.summary).toHaveBeenCalledWith("t1");
});

it("detects mistakes on immediate hand-in receipts as well as full results", () => {
  expect(resultHasMistakes({ show_results: false, score: 5, max_score: 10, score_percent: 50, answers: [] })).toBe(false);
  expect(resultHasMistakes({ show_results: true, score: 10, max_score: 10, score_percent: 100, answers: [] })).toBe(false);
  expect(resultHasMistakes({ show_results: true, score: 5, max_score: 10, score_percent: 50, answers: [] })).toBe(true);
  expect(resultHasMistakes({ show_results: true, score: 8, max_score: 10, analysis: { wrong_count: 1 }, answers: [] })).toBe(true);
});
