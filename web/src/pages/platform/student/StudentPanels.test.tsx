import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { QuestionAnswer } from "./StudentPanels";

it("offers T/F radio answers for judge questions without overwriting custom options", () => {
  const question = { question_id: "q1", type: "judge", content: "2 + 2 = 5", section_id: "s", header: "1", score_per_item: 5 };
  const onChange = vi.fn();
  const { rerender } = render(<QuestionAnswer question={question} value="T" onChange={onChange} />);
  expect(screen.getByRole("radio", { name: "T. 正确" })).toBeChecked();
  fireEvent.click(screen.getByRole("radio", { name: "F. 错误" }));
  expect(onChange).toHaveBeenCalledWith("F");
  rerender(<QuestionAnswer question={{ ...question, options: { A: "对", B: "错" } }} value="B" onChange={onChange} />);
  expect(screen.getByRole("radio", { name: "B. 错" })).toBeChecked();
});
