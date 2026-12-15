import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { LiveMonitor } from "./LiveMonitor";

vi.mock("../../../platform/platformRequest", () => ({
  platformRequest: async () => ({
    checked_at: "2026-12-12T12:00:00Z", presence_degraded: true,
    items: [
      {id: "a", display_name: "甲", student_no: "S001", status: "submitted", saved: 2, switches: 0, signals: 0},
      {id: "b", display_name: "乙", student_no: "S002", status: "silent", saved: 1, switches: 1, signals: 0},
    ],
  }),
}));

it("combines the roster query and status without changing the overall count", async () => {
  const onReview = vi.fn();
  const {rerender} = render(<LiveMonitor publication="demo" onReview={onReview}/>);
  const search = await screen.findByRole("searchbox", {name: "查找考生"});
  expect(screen.getByText(/暂用本地心跳/)).toBeInTheDocument();
  expect(screen.queryByRole("button", {name: "查看乙的答卷"})).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", {name: "查看甲的答卷"}));
  expect(onReview).toHaveBeenCalledWith("a");
  fireEvent.change(search, {target: {value: "s001"}});
  expect(screen.queryByText(/乙 · S002/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", {name: /需复核/}));
  expect(screen.getByText(/没有符合筛选条件/)).toBeInTheDocument();
  fireEvent.change(search, {target: {value: "乙"}});
  expect(screen.getByText(/乙 · S002/)).toBeInTheDocument();
  expect(screen.getByText("交卷 1 / 2")).toBeInTheDocument();
  rerender(<LiveMonitor publication="another"/>);
  expect(screen.queryByText(/乙 · S002/)).not.toBeInTheDocument();
  expect(await screen.findByRole("searchbox", {name: "查找考生"})).toHaveValue("");
});
