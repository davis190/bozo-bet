/* App Hub footer link: "Report a problem or idea". Vendor this file into a React app (copy it; no dependencies).

     <FeedbackLink send={(body) => api("/api/feedback", { method: "POST", body: JSON.stringify(body) })} />

   `send` posts {text, page, agent, screenshot?, name?} to the app's own signed-in endpoint, which calls
   apphub_feedback.web_submit (Python) and returns {id}. Styling is inline and uses system colors, so it fits any
   theme; pass className to style the link like the app's other footer links. Show it only to signed-in users. */
import { useEffect, useRef, useState } from "react";

type Body = { text: string; page: string; agent: string; screenshot?: string; name?: string };

const MAX = 4_000_000;
const box: React.CSSProperties = {
  background: "Canvas", color: "CanvasText", borderRadius: 14, padding: 20, width: "min(480px, calc(100vw - 32px))",
  boxShadow: "0 12px 40px rgb(0 0 0 / .25)", display: "grid", gap: 12, font: "inherit", border: "1px solid color-mix(in srgb, CanvasText 15%, transparent)",
};
const field: React.CSSProperties = {
  font: "inherit", color: "inherit", background: "transparent", borderRadius: 10, padding: "8px 10px", width: "100%",
  border: "1px solid color-mix(in srgb, CanvasText 25%, transparent)", boxSizing: "border-box",
};
const btn: React.CSSProperties = { font: "inherit", borderRadius: 10, padding: "8px 14px", cursor: "pointer", border: "1px solid color-mix(in srgb, CanvasText 25%, transparent)", background: "transparent", color: "inherit" };

export function FeedbackLink({ send, className, label = "Report a problem or idea" }: {
  send: (b: Body) => Promise<{ id: string }>; className?: string; label?: string;
}) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [shot, setShot] = useState<{ data: string; name: string } | null>(null);
  const [state, setState] = useState<{ busy?: boolean; err?: string; done?: string }>({});
  const area = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (!open) return;
    area.current?.focus();
    const k = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    addEventListener("keydown", k);
    return () => removeEventListener("keydown", k);
  }, [open]);
  const close = () => { setOpen(false); setText(""); setShot(null); setState({}); };
  const pick = (f: File | undefined) => {
    if (!f) return setShot(null);
    if (f.size > MAX) return setState({ err: "That image is too big (4 MB at most)." });
    const r = new FileReader();
    r.onload = () => { setShot({ data: String(r.result), name: f.name }); setState({}); };
    r.readAsDataURL(f);
  };
  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setState({ busy: true });
    try {
      const { id } = await send({ text, page: location.pathname + location.search, agent: navigator.userAgent.slice(0, 200),
        ...(shot ? { screenshot: shot.data, name: shot.name } : {}) });
      setState({ done: id });
    } catch (x) { setState({ err: (x as Error).message || "Couldn't send that. Try again." }); }
  };
  return (
    <>
      <button type="button" className={className} onClick={() => setOpen(true)}
        style={className ? undefined : { background: "none", border: 0, padding: 0, color: "inherit", opacity: .7, cursor: "pointer", font: "inherit", fontSize: 13, textDecoration: "underline" }}>
        {label}
      </button>
      {open && (
        <div onClick={close} style={{ position: "fixed", inset: 0, background: "rgb(0 0 0 / .4)", display: "grid", placeItems: "center", zIndex: 1000 }}>
          <form role="dialog" aria-modal="true" aria-label={label} onClick={(e) => e.stopPropagation()} onSubmit={submit} style={box}>
            <strong style={{ fontSize: 17 }}>{state.done ? "Thanks — got it" : label}</strong>
            {state.done ? (
              <>
                <span style={{ opacity: .75 }}>Logged as {state.done}. It goes on the list of things to fix or build.</span>
                <div style={{ display: "flex", justifyContent: "flex-end" }}><button type="button" style={btn} onClick={close}>Close</button></div>
              </>
            ) : (
              <>
                <textarea ref={area} value={text} onChange={(e) => setText(e.target.value)} rows={4} maxLength={4000} required
                  placeholder="What went wrong, or what would make this better?" style={{ ...field, resize: "vertical" }} />
                <label style={{ fontSize: 13, opacity: .8, display: "grid", gap: 4 }}>
                  Screenshot (optional)
                  <input type="file" accept="image/png,image/jpeg,image/webp,image/gif" onChange={(e) => pick(e.target.files?.[0])} />
                </label>
                {state.err && <span role="alert" style={{ color: "#d33", fontSize: 13 }}>{state.err}</span>}
                <div style={{ display: "flex", gap: 8, justifyContent: "flex-end" }}>
                  <button type="button" style={btn} onClick={close}>Cancel</button>
                  <button type="submit" disabled={state.busy || !text.trim()} style={{ ...btn, background: "CanvasText", color: "Canvas", fontWeight: 600 }}>
                    {state.busy ? "Sending…" : "Send"}
                  </button>
                </div>
              </>
            )}
          </form>
        </div>
      )}
    </>
  );
}
