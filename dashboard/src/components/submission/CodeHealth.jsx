// Code health on the run page (admins only): is the code convoluted or bloated?
// Advisory: nothing here is a finding, and it never affects triage or sign-off.
import React, { useState } from "react";
import Markdown from "../Markdown.jsx";
import { Modal } from "../ui.jsx";
import { useTheme } from "../../App.jsx";
import { HEALTH_ACTIVE, useCodeHealth, useRunCodeHealth } from "../../api/queries.js";
import { errorMessage } from "../../api/errors.js";
import { useToast } from "../Toast.jsx";
import { HEALTH_CATEGORIES, HEALTH_GRADES, downloadBlob, fmtDuration, fmtTokens, generateCodeHealthMd } from "./report.js";

const GRADE_TONE = { lean: "ok", some_bloat: "med", overbuilt: "high" };

function Grade({ grade }) {
  const tone = GRADE_TONE[grade] || "low";
  return (
    <span className="pill" style={{ color: `var(--${tone})`, background: `var(--${tone}-bg)` }}>
      {HEALTH_GRADES[grade] || "Not graded"}
    </span>
  );
}

const loc = (file, a, b) => (b && b !== a ? `${file}:${a}-${b}` : `${file}:${a}`);

function Stat({ label, value, hint }) {
  return (
    <div className="hstat" title={hint}>
      <div className="v mono">{value}</div>
      <div className="lbl">{label}</div>
    </div>
  );
}

function ReportBody({ report }) {
  const m = report.metrics || {};
  const dup = m.duplication || {};
  const missing = Object.entries(m.tools || {}).filter(([, v]) => v !== "ok").map(([k]) => k);
  return (
    <div className="health-body">
      <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
        <Grade grade={report.grade} />
        <span className="est" title="Graded by the LLM from the metrics and the worst files">LLM estimate</span>
      </div>
      {report.summary && <Markdown text={report.summary} className="narr" />}

      <div className="hstats">
        <Stat label="functions" value={m.functions ?? 0} hint={`${m.nloc ?? 0} lines of code in ${m.files ?? 0} files`} />
        <Stat label="avg complexity" value={m.avg_ccn ?? 0} />
        <Stat label={`complexity ≥ ${m.thresholds?.ccn ?? 15}`} value={m.complex_functions ?? 0} />
        <Stat label="duplicated" value={`${dup.percentage ?? 0}%`} hint={`${dup.duplicated_lines ?? 0} lines in ${dup.clones ?? 0} copied blocks`} />
        <Stat label="possibly unused" value={m.unused?.count ?? 0} hint="Python only (vulture)" />
      </div>

      <h4>Suggestions</h4>
      {(report.items || []).length === 0 ? (
        <div className="muted" style={{ fontSize: ".86rem" }}>Nothing to simplify in the code that was reviewed.</div>
      ) : report.items.map((it) => (
        <div key={it.ref} className="hitem">
          <div style={{ display: "flex", gap: 8, alignItems: "baseline", flexWrap: "wrap" }}>
            <b className="mono" style={{ color: "var(--text)" }}>{it.ref}</b>
            <span className="src">{HEALTH_CATEGORIES[it.category] || it.category}</span>
            <b style={{ color: "var(--text)", fontWeight: 600 }}>{it.title}</b>
            <span className="muted" style={{ marginLeft: "auto", fontSize: ".78rem" }}>{it.effort} effort</span>
          </div>
          <div className="path mono">{loc(it.file, it.line_start, it.line_end)}</div>
          <Markdown text={it.problem} className="narr" />
          {it.simpler && <div className="hsimpler"><span className="lbl">Simpler</span><Markdown text={it.simpler} /></div>}
        </div>
      ))}

      {(m.worst_functions || []).length > 0 && (
        <>
          <h4>Most complex functions</h4>
          <table className="tbl">
            <thead><tr><th>Function</th><th>Location</th><th className="num">CCN</th><th className="num">Lines</th></tr></thead>
            <tbody>
              {m.worst_functions.slice(0, 10).map((f, i) => (
                <tr key={i}><td className="mono">{f.name}</td><td className="mono muted">{f.file}:{f.start}</td>
                  <td className="num">{f.ccn}</td><td className="num">{f.nloc}</td></tr>
              ))}
            </tbody>
          </table>
        </>
      )}

      {(dup.top || []).length > 0 && (
        <>
          <h4>Copied blocks</h4>
          <ul className="hlist">
            {dup.top.slice(0, 8).map((c, i) => (
              <li key={i} className="mono">{loc(c.a.file, c.a.start, c.a.end)} ≈ {loc(c.b.file, c.b.start, c.b.end)}
                <span className="muted"> · {c.lines} lines</span></li>
            ))}
          </ul>
        </>
      )}

      {(m.unused?.top || []).length > 0 && (
        <>
          <h4>Possibly unused</h4>
          <ul className="hlist">
            {m.unused.top.slice(0, 10).map((u, i) => (
              <li key={i}><span className="mono">{u.file}:{u.line}</span> {u.message}
                <span className="muted"> · {u.confidence}%</span></li>
            ))}
          </ul>
          <div className="muted" style={{ fontSize: ".76rem" }}>
            Check before deleting: code called only by a framework, by name or from another repo shows up here too.
          </div>
        </>
      )}

      {report.error && <div className="banner note" style={{ margin: 0 }}>{report.error}</div>}
      {missing.length > 0 && (
        <div className="muted" style={{ fontSize: ".76rem" }}>Not measured: {missing.join(", ")} isn&rsquo;t installed on the worker.</div>
      )}
      <div className="muted" style={{ fontSize: ".76rem" }}>
        {report.model ? <>Reviewed by <span className="mono">{report.model}</span> · {fmtTokens(report.prompt_tokens)} in / {fmtTokens(report.completion_tokens)} out · </> : null}
        {fmtDuration(report.duration_seconds)} · requested by {report.requested_by === "auto" ? "the scan" : report.requested_by}
      </div>
    </div>
  );
}

export default function CodeHealth({ sub }) {
  const { theme } = useTheme();
  const toast = useToast();
  const [open, setOpen] = useState(false);
  const { data: report, isError, error } = useCodeHealth(sub.id, true);
  const run = useRunCodeHealth(sub.id);
  const busy = run.isPending || HEALTH_ACTIVE.has(report?.status);
  const start = () => run.mutate(undefined, {
    onSuccess: () => toast("Code health report queued"),
    onError: (e) => toast(errorMessage(e, "Couldn't start the code health report"), { bad: true }),
  });
  const runButton = (label) => (
    <button className="btn sm" disabled={busy} onClick={start}
      title="Measures complexity, duplication and dead code, then has the LLM review the worst files">
      {busy ? <><span className="spin" /> Working…</> : label}
    </button>
  );

  let body;
  if (isError) body = <div className="muted">{errorMessage(error, "Couldn't load the code health report")}</div>;
  else if (!report) body = <div className="muted">Loading…</div>;
  else if (HEALTH_ACTIVE.has(report.status)) {
    body = <div className="muted"><span className="spin" /> {report.status === "queued" ? "Waiting for a worker…" : "Measuring and reviewing…"}</div>;
  } else if (report.status === "none") {
    body = (
      <>
        <div className="muted" style={{ fontSize: ".84rem", marginBottom: 8 }}>
          {!report.enabled ? "Automatic reports are off (Settings → Analysis → Code health)."
            : report.is_pr ? "Pull request runs don't get one automatically."
              : "This run was scanned before code health was turned on."}
        </div>
        {runButton("Run code health")}
      </>
    );
  } else if (report.status === "failed") {
    body = (
      <>
        <div className="result bad" style={{ display: "block", fontSize: ".8rem", marginBottom: 8 }}>Failed: {report.error}</div>
        {runButton("Try again")}
      </>
    );
  } else {
    const items = report.items || [];
    body = (
      <>
        <div style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 6 }}>
          <Grade grade={report.grade} />
          <span className="muted" style={{ fontSize: ".8rem" }}>{items.length} suggestion{items.length !== 1 ? "s" : ""}</span>
        </div>
        {report.summary && <Markdown text={report.summary} className="narr" />}
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 8 }}>
          <button className="btn sm" onClick={() => setOpen(true)}>Open report</button>
          <button className="btn sm" title="Simplification suggestions for an AI coding agent: refactors only, behaviour unchanged"
            onClick={() => downloadBlob(generateCodeHealthMd(sub, report), "CODE_HEALTH.md", "text/markdown")}>
            ↓ CODE_HEALTH.md
          </button>
          {runButton("Re-run")}
        </div>
      </>
    );
  }

  return (
    <section className="panel panel-b" data-tour="run-code-health">
      <div style={{ display: "flex", alignItems: "center", gap: 8, marginBottom: ".7rem" }}>
        <span className="panel-t" style={{ margin: 0 }}>Code health</span>
        <span className="est" title="Only admins see this; it isn't part of triage or sign-off">admin · advisory</span>
      </div>
      {body}
      {open && report?.status === "complete" && (
        <Modal theme={theme} title="Code health" subtitle={`${sub.repo_full_name} @ ${sub.commit_sha.slice(0, 12)}`}
          width={860} onClose={() => setOpen(false)}>
          <ReportBody report={report} />
        </Modal>
      )}
    </section>
  );
}
