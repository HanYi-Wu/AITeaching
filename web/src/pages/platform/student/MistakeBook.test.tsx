import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, expect, it, vi } from "vitest";
import { MistakeBook } from "./MistakeBook";
import { platformRequest } from "../../../platform/platformRequest";
import { fetchStudentAiStatus, studentAi } from "../../../platform/studentAiApi";

vi.mock("../../../platform/platformRequest", () => ({platformRequest: vi.fn(), buildQuery: () => "?attempt_id=t1"}));
vi.mock("../../../platform/studentAiApi", () => ({
  fetchStudentAiStatus: vi.fn(),
  studentAi: { hint: vi.fn(), explain: vi.fn(), followup: vi.fn(), variant: vi.fn(), checkVariant: vi.fn(), summary: vi.fn() },
}));
vi.mock("../../../components/ContentWithPrimeBrush", () => ({ ContentWithPrimeBrush: ({text}:{text:string}) => <span>{text}</span> }));

const enabled = { enabled: true, code: "ok", reason: null, max_followup_turns: 3, max_followup_chars: 80, max_variants: 3 };

beforeEach(() => {
  vi.mocked(platformRequest).mockReset();
  vi.mocked(fetchStudentAiStatus).mockResolvedValue({ ...enabled, enabled: false, code: "school_ai_disabled", reason: "off" });
});

it("hides the answer until review and reschedules only the chosen mistake", async () => {
  vi.mocked(platformRequest).mockResolvedValueOnce({items:[{id:"a", title:"周测", attempt_id:"t1", question_id:"q1", tags:["函数"], frequency:2}]})
    .mockResolvedValueOnce({results:[{answers:[{question_id:"q1",is_correct:false,content:"1+1=?", correct_answer:"2"}]}]})
    .mockResolvedValueOnce({stage:1, due_at:"2099-01-01T12:00:00Z"});
  render(<MistakeBook/>);
  await userEvent.click(await screen.findByText("开始复习"));
  expect(await screen.findByText("1+1=?")).toBeInTheDocument();
  expect(screen.queryByText("参考答案：2")).toBeNull();
  expect(screen.queryByText("给个提示")).toBeNull();
  await userEvent.click(screen.getByText("对照答案"));
  expect(screen.getByText("参考答案：2")).toBeInTheDocument();
  expect(screen.queryByText("AI 解析")).toBeNull();
  await userEvent.click(screen.getByText("已掌握"));
  expect(await screen.findByText(/下次 .*2099/)).toBeInTheDocument();
  expect(platformRequest).toHaveBeenCalledWith("/api/student/mistakes/a?understood=true", {method:"POST"});
});

it("offers a spoiler-free hint before the answer and AI explanation after it when AI is enabled", async () => {
  vi.mocked(fetchStudentAiStatus).mockResolvedValue(enabled);
  vi.mocked(studentAi.hint).mockResolvedValue({ hint: "想想加法的含义" });
  vi.mocked(studentAi.explain).mockResolvedValue({
    explanation: { answer: "2", steps: ["一加一", "等于二"], pitfall: "别数错", missed_points: [] },
    cached: false, followups: [], followup_remaining: 3,
  });
  vi.mocked(studentAi.followup).mockResolvedValue({
    answer: "因为 1+1 就是 2", turn: 1, followup_remaining: 2,
    followups: [{ turn: 1, question: "能再讲白一点吗？", answer: "因为 1+1 就是 2" }],
  });
  vi.mocked(platformRequest).mockResolvedValueOnce({items:[{id:"a", title:"周测", attempt_id:"t1", question_id:"q1", tags:[], frequency:1}]})
    .mockResolvedValueOnce({results:[{answers:[{question_id:"q1",is_correct:false,content:"1+1=?", type:"single_choice", correct_answer:"2"}]}]});
  render(<MistakeBook/>);
  await userEvent.click(await screen.findByText("开始复习"));
  await userEvent.click(await screen.findByText("给个提示"));
  expect(await screen.findByText("想想加法的含义")).toBeInTheDocument();
  expect(studentAi.hint).toHaveBeenCalledWith({ attempt_id: "t1", question_id: "q1" });
  expect(screen.queryByText("参考答案：2")).toBeNull();

  await userEvent.click(screen.getByText("对照答案"));
  await userEvent.click(await screen.findByText("AI 解析"));
  expect(await screen.findByText("等于二")).toBeInTheDocument();
  expect(screen.getByText("别数错")).toBeInTheDocument();
  await userEvent.click(screen.getByText("能再讲白一点吗？"));
  expect(await screen.findByText("因为 1+1 就是 2")).toBeInTheDocument();
  expect(studentAi.followup).toHaveBeenCalledWith({ attempt_id: "t1", question_id: "q1" }, "能再讲白一点吗？");
  expect(screen.getByPlaceholderText(/还剩 2\/3 次/)).toHaveAttribute("maxLength", "80");
});
