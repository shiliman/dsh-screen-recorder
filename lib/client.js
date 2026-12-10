/**
 * dsh-screen-recorder（client）：右侧栏「录屏」小条目。
 * 状态四种：idle / selecting（等拖框）/ recording / done；
 * 读不到状态时给 stale，不把 null 画成"未运行"。
 */
window.__ModuleLoader__.load({
  id: "dsh-screen-recorder",
  factory: (require) => {
    const react = require("react");
    const h = react.createElement;
    const { useState, useEffect, useCallback, useRef } = react;

    const STEP_MS = 2000;
    const MSG_TTL_MS = 6000;

    const S = {
      wrap: { display: "flex", flexDirection: "column", gap: "12px", padding: "14px", fontSize: "13px" },
      card: { border: "1px solid var(--dsw-alias-border-l1, #333)", borderRadius: "10px", padding: "12px", background: "var(--dsw-alias-bg-layer-1, #1b1b1b)" },
      row: { display: "flex", alignItems: "center", gap: "8px", justifyContent: "space-between" },
      dot: (color) => ({ width: "8px", height: "8px", borderRadius: "999px", background: color, display: "inline-block", flex: "0 0 auto" }),
      muted: { color: "var(--dsw-alias-label-secondary, #9a9a9a)", fontSize: "12px", lineHeight: "1.5", wordBreak: "break-all" },
      warn: { color: "#d9a13b", fontSize: "12px", lineHeight: "1.5", wordBreak: "break-all" },
      ok: { color: "#3ecf8e", fontSize: "12px", lineHeight: "1.5", breakAll: "break-all" },
      btn: { border: "1px solid var(--dsw-alias-border-l2, #3a3a3a)", borderRadius: "8px", background: "var(--dsw-alias-bg-layer-2, #252525)", color: "inherit", padding: "6px 12px", cursor: "pointer", fontSize: "13px" },
      btnOff: { border: "1px solid var(--dsw-alias-border-l2, #2a2a2a)", borderRadius: "8px", background: "transparent", color: "var(--dsw-alias-label-secondary, #9a9a9a)", padding: "6px 12px", cursor: "not-allowed", fontSize: "13px" },
      kbd: { fontFamily: "Consolas, monospace", fontSize: "12px", color: "var(--dsw-alias-label-secondary, #9a9a9a)" },
    };

    const clock = (ts) => {
      try {
        return new Date(ts).toLocaleTimeString("zh-CN", { hour12: false });
      } catch {
        return "";
      }
    };

    function mmss(sec) {
      const s = Math.max(0, Math.floor(sec));
      return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
    }

    function Recorder() {
      const [st, setSt] = useState(null);
      const [phase, setPhase] = useState("loading");
      const [lastAt, setLastAt] = useState(0);
      const [busy, setBusy] = useState(false);
      const [msg, setMsg] = useState(null);
      const [now, setNow] = useState(Date.now());
      const hadData = useRef(false);

      const load = useCallback(async () => {
        try {
          const r = await fetch("/dsh-screen-recorder/status", { cache: "no-store" });
          const text = await r.text();
          if (!r.ok) throw new Error("HTTP " + r.status + (text ? " · " + text.slice(0, 80) : ""));
          let j;
          try {
            j = JSON.parse(text);
          } catch {
            throw new Error("返回不是 JSON");
          }
          if (!j || !j.ok) throw new Error((j && (j.message || j.error)) || "接口返回失败");
          setSt(j.data || null);
          setPhase("ok");
          setLastAt(Date.now());
          hadData.current = true;
        } catch (e) {
          setPhase(hadData.current ? "stale" : "error");
          setMsg({ text: "状态读取失败：" + (e && e.message ? e.message : String(e)), at: Date.now(), tone: "warn" });
        }
      }, []);

      useEffect(() => {
        load();
        const t = setInterval(load, STEP_MS);
        return () => clearInterval(t);
      }, [load]);

      useEffect(() => {
        const t = setInterval(() => setNow(Date.now()), 1000);
        return () => clearInterval(t);
      }, []);

      useEffect(() => {
        if (!msg) return undefined;
        const t = setTimeout(() => setMsg(null), MSG_TTL_MS);
        return () => clearTimeout(t);
      }, [msg]);

      const call = useCallback(
        async (path, label) => {
          setBusy(true);
          try {
            const r = await fetch(path, { method: "POST" });
            const text = await r.text();
            let j = null;
            try {
              j = text ? JSON.parse(text) : null;
            } catch {
              j = null;
            }
            if (j && j.ok) {
              setMsg({ text: j.already ? label + "：本来就在跑" : label + "：已发送", at: Date.now(), tone: "info" });
            } else {
              setMsg({ text: label + "失败：" + ((j && (j.error || j.message)) || "HTTP " + r.status), at: Date.now(), tone: "warn" });
            }
          } catch (e) {
            setMsg({ text: label + "失败：" + (e && e.message ? e.message : String(e)), at: Date.now(), tone: "warn" });
          } finally {
            setBusy(false);
            await load();
          }
        },
        [load]
      );

      const state = st && st.state ? st.state : "idle";
      const recording = state === "recording";
      const selecting = state === "selecting";
      const running = recording || selecting;
      const noTools = !!(st && (st.pythonOk === false || st.recorderOk === false));
      const dotColor = running ? "#3ecf8e" : state === "interrupted" ? "#d9a13b" : phase === "stale" ? "#d9a13b" : phase === "ok" ? "#8a8a8a" : "#8a8a8a";

      const osz = st && st.outSize;
      let line = (osz && osz[0] && osz[1] ? osz[0] + "×" + osz[1] : "跟随框比例") + " · 30fps";
      if (phase === "loading") line += " · 正在读取状态…";
      else if (phase === "error") line += " · 状态接口不可用";
      else if (phase === "stale") line += " · 上次读到的状态（" + clock(lastAt) + "）";
      else if (selecting) line += " · 等你在屏幕上拖框（回车开始）";
      else if (recording && st && st.started) line += " · 录制中 " + mmss(now / 1000 - st.started);
      else if (state === "interrupted") line += " · 上次录制中断（进程已退出，控制条已消失）";
      else if (state === "done" && st && st.seconds) line += " · 已保存 " + st.seconds + "s";
      else line += " · 未在录";

      return h(
        "div",
        { style: S.wrap },
        h(
          "div",
          { style: S.card },
          h(
            "div",
            { style: S.row },
            h("span", { style: { fontWeight: 600 } }, "小范围录屏"),
            h("span", { style: S.dot(dotColor) })
          ),
          h("div", { style: S.muted }, line),
          st && st.state === "done" && st.out
            ? h("div", { style: S.ok }, "最近一份：" + st.out)
            : null,
          noTools
            ? h(
                "div",
                { style: S.warn },
                !st.pythonOk ? "找不到 Python：dsh-primary-runtime" : "找不到录制脚本：" + (st.recorder || "")
              )
            : null,
          h(
            "div",
            { style: { display: "flex", gap: "8px", marginTop: "10px", flexWrap: "wrap" } },
            h(
              "button",
              { style: busy || running || noTools ? S.btnOff : S.btn, onClick: () => call("/dsh-screen-recorder/start", "开始录屏"), disabled: busy || running || noTools },
              running ? (selecting ? "等拖框…" : "录制中") : busy ? "启动中…" : "开始录屏"
            ),
            h(
              "button",
              { style: busy || !running ? S.btnOff : S.btn, onClick: () => call("/dsh-screen-recorder/stop", "停止"), disabled: busy || !running },
              "停止"
            ),
            h(
              "button",
              { style: S.btn, onClick: () => call("/dsh-screen-recorder/open", "打开文件夹"), disabled: busy },
              "打开文件夹"
            )
          ),
          msg
            ? h(
                "div",
                { style: msg.tone === "warn" ? { ...S.warn, marginTop: "8px" } : { ...S.muted, marginTop: "8px" } },
                clock(msg.at) + " " + msg.text
              )
            : null
        ),
        h(
          "div",
          { style: S.muted },
          "开始后在屏幕上拖一个框，回车开录。录制中：拖控制条平移取景、拖框的四边或四角改大小（宽高自由，不裁不拉伸；比例和成片对不上时四周补黑边）、点「锁定」固定位置；控制条上是暂停、结束（保存）、取消（丢弃）。按键 ",
          h("span", { style: S.kbd }, "Ctrl+PgUp / PgDn"),
          " 缩放，",
          h("span", { style: S.kbd }, "Ctrl+方向键"),
          " 平移。"
        )
      );
    }

    const apply = (ctx) => {
      ctx.inject(["sidebarRightTabs"], (owner) => {
        const tabs = owner.get("sidebarRightTabs");
        if (!tabs) return;
        const title = () => "录屏";
        owner.effect(() =>
          tabs.register({
            id: "dsh-screen-recorder",
            kind: "dsh-screen-recorder",
            priority: "extension",
            title,
            guide: [{ order: 41, title }],
          })
        );
        owner.slots.inject("sidebar.right.pane.tab", () =>
          owner.slots.register(
            { name: "sidebar.right.pane.tab", key: "dsh-screen-recorder", label: title },
            () => h(Recorder)
          )
        );
      });
    };

    return { name: "dsh-screen-recorder", inject: ["slots", "sidebarRightTabs"], apply };
  },
});
