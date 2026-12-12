import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import { MistakeBook } from "./MistakeBook";
import { platformRequest } from "../../../platform/platformRequest";

vi.mock("../../../platform/platformRequest", () => ({platformRequest: vi.fn(), buildQuery: () => "?attempt_id=t1"}));
vi.mock("../../../components/ContentWithPrimeBrush", () => ({ ContentWithPrimeBrush: ({text}:{text:string}) => <span>{text}</span> }));

it("hides the answer until review and reschedules only the chosen mistake", async () => {
  vi.mocked(platformRequest).mockResolvedValueOnce({items:[{id:"a", title:"周测", attempt_id:"t1", question_id:"q1", tags:["函数"], frequency:2}]})
    .mockResolvedValueOnce({results:[{answers:[{question_id:"q1",is_correct:false,content:"1+1=?", correct_answer:"2"}]}]})
    .mockResolvedValueOnce({stage:1, due_at:"2099-01-01T12:00:00Z"});
  render(<MistakeBook/>);
  await userEvent.click(await screen.findByText("开始复习"));
  expect(await screen.findByText("1+1=?")).toBeInTheDocument();
  expect(screen.queryByText("参考答案：2")).toBeNull();
  await userEvent.click(screen.getByText("对照答案"));
  expect(screen.getByText("参考答案：2")).toBeInTheDocument();
  await userEvent.click(screen.getByText("已掌握"));
  expect(await screen.findByText(/下次 .*2099/)).toBeInTheDocument();
  expect(platformRequest).toHaveBeenCalledWith("/api/student/mistakes/a?understood=true", {method:"POST"});
});
