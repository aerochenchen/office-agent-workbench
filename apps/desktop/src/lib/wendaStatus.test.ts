import { describe, expect, it } from "vitest";
import { WENDA_SWITCH_OFF, wendaLamp, wendaStatusText } from "./wendaStatus";

const FORBIDDEN = ["http", "8091", "令牌", "MCP", "Bearer", "mcp.token"];

describe("wendaStatusText", () => {
  it("covers the three companion states without connection details", () => {
    const texts = [
      wendaStatusText("ready"),
      wendaStatusText("stopped"),
      wendaStatusText("absent"),
      WENDA_SWITCH_OFF,
    ];
    expect(texts[0]).toContain("页码或节");
    expect(texts[1]).toContain("没在运行");
    expect(texts[2]).toContain("没检测到");
    for (const text of texts) {
      for (const word of FORBIDDEN) {
        expect(text.includes(word)).toBe(false);
      }
    }
  });

  it("lights only when the switch is on and 问答通 is ready", () => {
    expect(wendaLamp("ready", true)).toEqual({ tone: "ready", label: "就绪" });
    expect(wendaLamp("stopped", true).tone).toBe("wait");
    expect(wendaLamp("absent", true).tone).toBe("off");
    expect(wendaLamp("ready", false)).toEqual({ tone: "off", label: "已关闭" });
  });
});
