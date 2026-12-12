import { it, expect } from "vitest";
import { localTask, navigationEvent, workflowMessage } from "../agent-chat/teachingWorkflow";

it("routes explicit navigation locally but never shortcuts a write", async () => {
  window.addEventListener(navigationEvent, e => {
    expect((e as CustomEvent).detail).toBe("bank");
    e.preventDefault();
  }, {once:true});
  expect(await localTask("打开题库")?.()).toContain("已打开题库");
  expect(localTask("打开题库然后修改题目")).toBeNull();
  expect(workflowMessage("组卷")).toBe("组卷");
  const plan = workflowMessage("/组卷 一次函数练习");
  expect(plan).toContain("bank.create_items");
  expect(plan).toContain("exam.validate_paper");
  expect(plan).toContain("等待确认");
});
