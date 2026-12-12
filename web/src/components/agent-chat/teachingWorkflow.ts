import { platformRequest } from "../../platform/platformRequest";
import { confirmDialog } from "../../lib/confirmDialog";
import { notifyContentLibraryChanged } from "../../lib/contentEvents";

const pages = {
  "工作台": "teacher-home", "知识图谱": "graph", "题库": "bank", "模板": "template", "组卷": "compose",
  "试卷": "papers", "学生": "students", "分析": "analysis", "手册": "help", "设置": "settings",
} as const;
export const navigationEvent = "originreach:teacher-navigation";
export function localTask(text: string): (() => Promise<string>) | null {
  const label = text.match(/^(?:请)?(?:打开|进入|切换到|前往)(工作台|知识图谱|题库|模板|组卷|试卷|学生|分析|手册|设置)(?:页|页面)?[。！!]?$/u)?.[1];
  if (label && Object.prototype.hasOwnProperty.call(pages, label)) return async () => {
    const handled = !window.dispatchEvent(new CustomEvent(navigationEvent, {
      cancelable: true, detail: pages[label as keyof typeof pages],
    }));
    return handled ? "已打开" + label + "（本地操作）" : "当前账号无法打开此页面。";
  };
  if (/^(?:撤销上次整理|撤销上次标签修改|\/撤销)$/.test(text)) return async () => {
    const path = "/api/organizer/last-agent-change";
    const previous = await platformRequest<{ token: string; item: string; kind: string; scope: string }>(path);
    if (text === "撤销上次标签修改" && previous.kind !== "tags") return "最近一次整理为移动操作，不是标签修改。";
    if (!await confirmDialog("将恢复「" + previous.item + "」之前的" + (previous.kind === "tags" ? "标签" : "文件夹") + "，是否继续？", "撤销智能体整理")) return "已取消。";
    await platformRequest(path + "/" + encodeURIComponent(previous.token) + "/undo", {method: "POST"});
    if (previous.scope === "bank" || previous.scope === "template") notifyContentLibraryChanged(previous.scope === "bank" ? "question" : "template");
    return "已撤销上次整理。重新进入对应页面可查看结果。";
  };
  if (text === "/帮助") return async () => "打开题库、进入试卷等导航直接在本机处理。输入 /组卷 加出题要求，可连续出题、组卷、校验并等待确认。输入 /撤销 可恢复30分钟内上一次智能体贴标签或移动模板、组卷的操作。";
  return null;
}

export function workflowMessage(text: string) {
  if (!/^\/组卷\s+/.test(text)) return text;
  return text.replace(/^\/组卷\s+/, "") +
    "\n【连续组卷任务】用 agent.set_task_plan 建立清单，逐步更新状态。核对学科、题量、分值、模板，缺项一次问完。先检索已有题，需要新题用 bank.create_items 一次预览并确认。按实际成功题号组卷，用 exam.validate_paper 校验，失败不发布。输出题号、分值、总分、校验结果并保存草稿。仅当我明确要求发布时，核实文件夹、班级或学生及截止时间，再用 exam.publish_online_paper 等待确认；不得把确认请求当作成功。";
}
