import type { WendaState } from "./types";

export type WendaLampTone = "ready" | "wait" | "off";

/** 连接页状态灯。就绪表示开关开着且问答通已连上。 */
export function wendaLamp(
  state: WendaState,
  enabled: boolean,
): { tone: WendaLampTone; label: string } {
  if (!enabled) return { tone: "off", label: "已关闭" };
  if (state === "ready") return { tone: "ready", label: "就绪" };
  if (state === "stopped") return { tone: "wait", label: "未打开" };
  return { tone: "off", label: "未安装" };
}

/** 连接页上的三句状态。不出现地址、令牌或 MCP。 */
export function wendaStatusText(state: WendaState): string {
  if (state === "ready") {
    return "可检索问答通里已入库的资料，结果带页码或节，数据留在本机。";
  }
  if (state === "stopped") {
    return "本机有问答通，但现在没在运行。文书通照常办文。";
  }
  return "没检测到问答通。文书通照常办文。";
}

export const WENDA_SWITCH_OFF =
  "已关闭。文书通不会检索问答通。";
