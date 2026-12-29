/* PennLedger UI — strictly DOM-only rendering (createElement/textContent, zero HTML string sinks). */
(() => {
  "use strict";

  const state = {
    categories: [],
    overviewSeq: 0,
    txSeq: 0,
    receiptSeq: 0,
    searchTimer: null,
  };

  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2).toLowerCase(), v);
      else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    for (const ch of children) {
      if (ch !== null && ch !== undefined) node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function fmtCents(cents) {
    const n = Number(cents || 0);
    const sign = n < 0 ? "-" : "";
    const abs = Math.abs(Math.round(n));
    const dollars = Math.floor(abs / 100).toLocaleString("en-US");
    const frac = String(abs % 100).padStart(2, "0");
    return `${sign}$${dollars}.${frac}`;
  }

  function showBanner(msg, isError = false) {
    const b = document.getElementById("statusBanner");
    b.textContent = msg;
    b.className = isError ? "banner error" : "banner";
  }

  function currentYearQuery() {
    const yr = document.getElementById("yearSelect").value;
    return yr ? `year=${encodeURIComponent(yr)}` : "";
  }

  function selectedStateTax() {
    const presetEl = document.getElementById("statePresetSelect");
    const rateEl = document.getElementById("stateRateInput");
    const rawPreset = presetEl ? presetEl.value : "PA:0.0307";
    const [label] = rawPreset.split(":");
    return {
      label: label === "Custom" ? "State" : (label || "State"),
      rate: rateEl ? (rateEl.value || "0.0307") : "0.0307",
    };
  }

  function updateExportLinks() {
    const yq = currentYearQuery();
    const fr = `federal_rate=${encodeURIComponent(document.getElementById("fedRateInput").value || "0.22")}`;
    const st = selectedStateTax();
    const sr = `state_rate=${encodeURIComponent(st.rate)}&state_label=${encodeURIComponent(st.label)}`;
    const q1 = yq ? `?${yq}` : "";
    const q2 = yq ? `?${yq}&${fr}&${sr}` : `?${fr}&${sr}`;
    document.getElementById("exportCsvLink").href = `/api/export/transactions.csv${q1}`;
    document.getElementById("exportMdLink").href = `/api/export/cpa.md${q2}`;
    document.getElementById("exportPdfLink").href = `/api/export/cpa.pdf${q2}`;
  }

  async function api(url, opts = {}) {
    const resp = await fetch(url, opts);
    const ct = resp.headers.get("content-type") || "";
    const body = ct.includes("application/json") ? await resp.json() : await resp.text();
    if (!resp.ok) {
      throw new Error((body && body.detail) || `HTTP ${resp.status}`);
    }
    return body;
  }

  function activateTab(tab) {
    document.querySelectorAll(".tab").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === tab));
    document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${tab}`));
    if (tab === "overview" || tab === "tax") loadOverview();
    if (tab === "transactions") { loadTransactions(); loadRules(); }
    if (tab === "receipts") loadReceipts();
  }

  async function loadHealth() {
    try {
      const h = await api("/api/health");
      const badge = document.getElementById("healthBadge");
      badge.textContent = h.mercury_token_configured
        ? "Mercury Read-Only Token Loaded"
        : "Offline / CSV Mode (no API token)";
      badge.className = h.mercury_token_configured ? "badge badge-ok" : "badge badge-muted";
    } catch (err) {
      showBanner(`Health check failed: ${err.message}`, true);
    }
  }

  async function loadCategories() {
    const data = await api("/api/categories");
    state.categories = data.categories || [];
    const sel = document.getElementById("ruleCategory");
    clear(sel);
    for (const c of state.categories) {
      sel.appendChild(el("option", { value: c.name, text: c.name }));
    }
  }

  async function loadOverview() {
    const seq = ++state.overviewSeq;
    const yq = currentYearQuery();
    const fr = encodeURIComponent(document.getElementById("fedRateInput").value || "0.22");
    const st = selectedStateTax();
    const sr = `state_rate=${encodeURIComponent(st.rate)}&state_label=${encodeURIComponent(st.label)}`;
    const qs = yq ? `?${yq}&federal_rate=${fr}&${sr}` : `?federal_rate=${fr}&${sr}`;
    try {
      const d = await api(`/api/overview${qs}`);
      if (seq !== state.overviewSeq) return;
      document.getElementById("kpiCash").textContent = fmtCents(d.runway.total_cash_cents);
      document.getElementById("kpiAccountsNote").textContent = `${d.accounts.length} synced Mercury account(s)`;
      document.getElementById("kpiIncome").textContent = fmtCents(d.pnl.income_cents);
      document.getElementById("kpiExpense").textContent = fmtCents(d.pnl.deductible_expense_cents);
      document.getElementById("kpiMealsNote").textContent =
        d.pnl.meals_non_deductible_cents > 0
          ? `Meals 50% adj: ${fmtCents(d.pnl.meals_non_deductible_cents)}`
          : "Includes 50% meals limit";
      const netEl = document.getElementById("kpiNet");
      netEl.textContent = fmtCents(d.pnl.net_profit_cents);
      netEl.className = d.pnl.net_profit_cents < 0 ? "kpi-value text-danger" : "kpi-value text-green";
      document.getElementById("kpiRunwayNote").textContent =
        d.runway.runway_months !== null
          ? `Est. runway: ${d.runway.runway_months} mo`
          : (d.runway.months_sampled ? "Cash-flow positive" : "Runway: import data");
      document.getElementById("uncategorizedNote").textContent =
        `${d.pnl.uncategorized_count} uncategorized · ${d.pnl.pending_count || 0} pending (excluded) · ${d.pnl.excluded_non_settled_count || 0} failed/cancelled (excluded)`;

      const mw = document.getElementById("monthlyTableWrap");
      clear(mw);
      const tbl = el("table");
      tbl.appendChild(el("thead", {}, [el("tr", {}, [el("th", { text: "Month" }), el("th", { text: "Income" }), el("th", { text: "Expenses" }), el("th", { text: "Net" })])]));
      const tb = el("tbody");
      if (!d.pnl.monthly.length) {
        tb.appendChild(el("tr", {}, [el("td", { colspan: "4", className: "muted", text: "No transactions yet. Import a Mercury CSV or sync read-only." })]));
      } else {
        for (const m of d.pnl.monthly) {
          tb.appendChild(el("tr", {}, [
            el("td", { text: m.month }),
            el("td", { className: "num", text: fmtCents(m.income_cents) }),
            el("td", { className: "num", text: fmtCents(m.expense_cents) }),
            el("td", { className: "num", text: fmtCents(m.net_cents) }),
          ]));
        }
      }
      tbl.appendChild(tb);
      mw.appendChild(tbl);

      const taxDiv = document.getElementById("taxBreakdown");
      clear(taxDiv);
      const kv = el("table", { className: "kv-table" });
      const stRateNum = Number(d.tax.state_rate ?? d.tax.pa_rate ?? 0.0307);
      const stPctLabel = `${(stRateNum * 100).toFixed(2).replace(/\.00$/, "")}%`;
      const stLabelRaw = String(d.tax.state_label || "State");
      const stRowLabel = (stRateNum === 0)
        ? `No State Income Tax (${stPctLabel})`
        : `${stLabelRaw} Income Tax (${stPctLabel})`;
      for (const [label, val] of [
        ["Net Profit (Schedule C est.)", fmtCents(d.tax.net_profit_cents)],
        ["Self-Employment Tax (92.35% × 15.3%)", fmtCents(d.tax.se_tax_cents)],
        ["50% SE Tax Deduction", fmtCents(d.tax.se_half_deduction_cents)],
        [`Federal Tax (${Math.round(Number(d.tax.federal_effective_rate) * 100)}% eff.)`, fmtCents(d.tax.federal_tax_cents)],
        [stRowLabel, fmtCents(d.tax.state_tax_cents ?? d.tax.pa_tax_cents)],
        ["Annual Estimated Total", fmtCents(d.tax.total_annual_estimated_tax_cents)],
        ["Quarterly Estimate (÷ 4)", fmtCents(d.tax.quarterly_estimated_payment_cents)],
      ]) {
        kv.appendChild(el("tr", {}, [el("td", { text: label }), el("td", { text: val })]));
      }
      taxDiv.appendChild(kv);
      taxDiv.appendChild(el("p", { className: "kpi-note mt-sm", text: d.tax.note }));

      const isAllYears = !document.getElementById("yearSelect").value;
      const limitLabel = fmtCents(d.threshold_1099_cents || 200000).replace(/\.00$/, "");
      document.getElementById("watch1099Heading").textContent = isAllYears
        ? "1099-NEC Watchlist (Per-Year Thresholds)"
        : `1099-NEC Watchlist (Non-Card >= ${limitLabel})`;
      const ww = document.getElementById("watch1099Wrap");
      clear(ww);
      const wt = el("table");
      wt.appendChild(el("thead", {}, [el("tr", {}, [el("th", { text: "Vendor" }), el("th", { text: "Methods" }), el("th", { text: "Paid" }), el("th", { text: "Status" })])]));
      const wtb = el("tbody");
      if (!d.watch_1099.length) {
        wtb.appendChild(el("tr", {}, [el("td", { colspan: "4", className: "muted", text: "No settled non-card contractor-eligible payouts yet." })]));
      } else {
        for (const r of d.watch_1099) {
          const rLim = fmtCents(r.threshold_cents || d.threshold_1099_cents || 200000).replace(/\.00$/, "");
          const vendorLabel = isAllYears && r.year ? `${r.vendor} (${r.year})` : r.vendor;
          wtb.appendChild(el("tr", {}, [
            el("td", { text: vendorLabel }),
            el("td", { text: (r.methods || []).join(", ") }),
            el("td", { className: "num", text: fmtCents(r.total_paid_cents) }),
            el("td", {}, [el("span", { className: r.threshold_reached ? "badge badge-warn" : "badge badge-ok", text: r.threshold_reached ? `FLAG >= ${rLim}` : `Below ${rLim}` })]),
          ]));
        }
      }
      wt.appendChild(wtb);
      ww.appendChild(wt);
      updateExportLinks();
    } catch (err) {
      if (seq === state.overviewSeq) showBanner(err.message, true);
    }
  }

  async function loadRules() {
    try {
      const d = await api("/api/rules");
      const wrap = document.getElementById("rulesList");
      clear(wrap);
      for (const r of d.rules || []) {
        wrap.appendChild(el("span", { className: "chip" }, [
          `${r.pattern} → ${r.category}${r.contractor_1099_eligible ? " (1099)" : ""}`,
          el("button", {
            type: "button",
            title: "Delete rule",
            text: "×",
            onClick: async () => {
              try {
                await api(`/api/rules/${r.id}`, { method: "DELETE" });
                await loadRules();
              } catch (err) {
                showBanner(err.message, true);
              }
            },
          }),
        ]));
      }
    } catch (err) {
      showBanner(err.message, true);
    }
  }

  async function loadTransactions() {
    const seq = ++state.txSeq;
    const params = new URLSearchParams();
    const yr = document.getElementById("yearSelect").value;
    const q = document.getElementById("txSearch").value.trim();
    if (yr) params.set("year", yr);
    if (q) params.set("q", q);
    try {
      const d = await api(`/api/transactions?${params.toString()}`);
      if (seq !== state.txSeq) return;
      const wrap = document.getElementById("txTableWrap");
      clear(wrap);
      const tbl = el("table");
      tbl.appendChild(el("thead", {}, [el("tr", {}, [
        el("th", { text: "Date" }),
        el("th", { text: "Counterparty" }),
        el("th", { text: "Method" }),
        el("th", { text: "Status" }),
        el("th", { text: "Amount" }),
        el("th", { text: "Category" }),
        el("th", { text: "1099?" }),
      ])]));
      const tb = el("tbody");
      const txs = d.transactions || [];
      if (!txs.length) {
        tb.appendChild(el("tr", {}, [el("td", { colspan: "7", className: "muted", text: "No transactions match this filter." })]));
      } else {
        for (const tx of txs) {
          const catSel = el("select");
          for (const c of state.categories) {
            const opt = el("option", { value: c.name, text: c.name });
            if (c.name === tx.category) opt.selected = true;
            catSel.appendChild(opt);
          }
          let prevCat = tx.category;
          let prev1099 = Boolean(tx.contractor_1099_eligible);
          const chk1099 = el("input", { type: "checkbox" });
          chk1099.checked = prev1099;
          catSel.addEventListener("change", async () => {
            try {
              // Omit contractor_1099_eligible so backend applies category default (R2-B2).
              const res = await api(`/api/transactions/${tx.id}`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ category: catSel.value }),
              });
              prevCat = catSel.value;
              prev1099 = Boolean(res.transaction && res.transaction.contractor_1099_eligible);
              chk1099.checked = prev1099;
              showBanner(`Updated ${tx.counterparty} → ${catSel.value}`);
            } catch (err) {
              catSel.value = prevCat;
              chk1099.checked = prev1099;
              showBanner(err.message, true);
            }
          });
          chk1099.addEventListener("change", async () => {
            try {
              await api(`/api/transactions/${tx.id}`, {
                method: "PATCH",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ category: prevCat, contractor_1099_eligible: chk1099.checked }),
              });
              prev1099 = chk1099.checked;
              showBanner(`Updated 1099-NEC flag for ${tx.counterparty}`);
            } catch (err) {
              chk1099.checked = prev1099;
              showBanner(err.message, true);
            }
          });
          const statusLower = String(tx.status || "").toLowerCase();
          const statusBadgeClass = ["failed", "cancelled", "canceled", "blocked", "reversed", "declined"].includes(statusLower)
            ? "badge badge-warn"
            : (statusLower === "pending" ? "badge badge-muted" : "badge badge-ok");
          tb.appendChild(el("tr", {}, [
            el("td", { text: tx.posted_at }),
            el("td", {}, [el("strong", { text: tx.counterparty }), tx.description ? el("div", { className: "kpi-note", text: tx.description }) : null]),
            el("td", { text: tx.payment_method }),
            el("td", {}, [el("span", { className: statusBadgeClass, text: tx.status || "posted" })]),
            el("td", { className: tx.amount_cents < 0 ? "num" : "num text-green", text: fmtCents(tx.amount_cents) }),
            el("td", {}, [catSel]),
            el("td", {}, [chk1099]),
          ]));
        }
      }
      tbl.appendChild(tb);
      wrap.appendChild(tbl);
    } catch (err) {
      if (seq === state.txSeq) showBanner(err.message, true);
    }
  }

  async function loadReceipts() {
    const seq = ++state.receiptSeq;
    try {
      const d = await api("/api/receipts");
      if (seq !== state.receiptSeq) return;
      const grid = document.getElementById("receiptsGrid");
      clear(grid);
      const list = d.receipts || [];
      if (!list.length) {
        grid.appendChild(el("div", { className: "card muted", text: "No receipts uploaded yet." }));
        return;
      }
      for (const r of list) {
        const card = el("div", { className: "card receipt-card" });
        card.appendChild(el("h2", { text: r.title }));
        card.appendChild(el("img", { src: `/api/receipts/${r.id}/image`, alt: r.title }));
        card.appendChild(el("p", {
          className: "kpi-note mt-sm",
          text: `${r.vendor || "Unknown vendor"} · ${r.receipt_date || "no date"} · ${r.amount_cents != null ? fmtCents(r.amount_cents) : "no amount"} · ${r.ocr_engine}`,
        }));
        if (r.ocr_text) card.appendChild(el("pre", { className: "receipt-pre", text: r.ocr_text }));
        const actions = el("div", { className: "form-row wrap mt-sm" });
        if (r.matched_transaction_id) {
          actions.appendChild(el("span", { className: "badge badge-ok", text: `Matched tx ${r.matched_transaction_id.slice(0, 8)}` }));
        } else if ((r.candidates || []).length) {
          const top = r.candidates[0];
          actions.appendChild(el("button", {
            type: "button",
            className: "btn btn-primary",
            text: `Match ${top.counterparty} (${fmtCents(top.amount_cents)})`,
            onClick: async () => {
              try {
                await api(`/api/receipts/${r.id}/match`, {
                  method: "POST",
                  headers: { "Content-Type": "application/json" },
                  body: JSON.stringify({ transaction_id: top.transaction_id }),
                });
                await loadReceipts();
              } catch (err) {
                showBanner(err.message, true);
              }
            },
          }));
        }
        actions.appendChild(el("button", {
          type: "button",
          className: "btn btn-danger",
          text: "Delete",
          onClick: async () => {
            try {
              await api(`/api/receipts/${r.id}`, { method: "DELETE" });
              await loadReceipts();
            } catch (err) {
              showBanner(err.message, true);
            }
          },
        }));
        card.appendChild(actions);
        grid.appendChild(card);
      }
    } catch (err) {
      if (seq === state.receiptSeq) showBanner(err.message, true);
    }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    document.querySelectorAll(".tab").forEach((btn) => btn.addEventListener("click", () => activateTab(btn.dataset.tab)));
    document.getElementById("yearSelect").addEventListener("change", () => { loadOverview(); loadTransactions(); });
    document.getElementById("recalcTaxBtn").addEventListener("click", loadOverview);
    const presetSel = document.getElementById("statePresetSelect");
    const rateInput = document.getElementById("stateRateInput");
    if (presetSel && rateInput) {
      presetSel.addEventListener("change", () => {
        const [, val] = presetSel.value.split(":");
        if (val !== "custom") {
          rateInput.value = val;
          loadOverview();
        }
      });
      rateInput.addEventListener("input", () => {
        presetSel.value = "Custom:custom";
      });
    }
    document.getElementById("txSearch").addEventListener("input", () => {
      clearTimeout(state.searchTimer);
      state.searchTimer = setTimeout(loadTransactions, 180);
    });

    document.getElementById("syncMercuryBtn").addEventListener("click", async () => {
      try {
        const res = await api("/api/mercury/sync", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            start: document.getElementById("syncStart").value || null,
            end: document.getElementById("syncEnd").value || null,
          }),
        });
        const truncNote = res.truncated ? " (WARNING: hit page cap; narrow Start/End dates to fetch older rows.)" : "";
        showBanner(`Synced ${res.accounts_synced} account(s): ${res.inserted} new, ${res.updated} updated.${truncNote}`, Boolean(res.truncated));
        loadOverview();
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    const loadDemoBtn = document.getElementById("loadDemoBtn");
    if (loadDemoBtn) {
      loadDemoBtn.addEventListener("click", async () => {
        try {
          const res = await api("/api/demo/seed", { method: "POST" });
          await Promise.all([loadOverview(), loadTransactions(), loadRules()]);
          showBanner(
            `Loaded sample business (${res.business_name}): ${res.inserted} new, ${res.updated} updated transactions, ${res.rules_seeded} auto-tag rules.`
          );
        } catch (err) {
          showBanner(err.message, true);
        }
      });
    }

    const csvFmtSel = document.getElementById("csvBankFormat");
    const csvInvChk = document.getElementById("csvInvertSign");
    if (csvFmtSel && csvInvChk) {
      csvFmtSel.addEventListener("change", () => {
        csvInvChk.checked = csvFmtSel.value === "amex";
      });
    }

    document.getElementById("csvImportForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const file = document.getElementById("csvFileInput").files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      fd.append("account_label", document.getElementById("csvAccountLabel").value || "Bank CSV Import");
      const fmtEl = document.getElementById("csvBankFormat");
      const invEl = document.getElementById("csvInvertSign");
      const fmtVal = fmtEl ? fmtEl.value : "auto";
      fd.append("bank_format", fmtVal);
      // Send "" on Auto-detect + unchecked so server-side Amex auto-invert triggers cleanly.
      const invVal = (fmtVal === "auto" && !(invEl && invEl.checked))
        ? ""
        : (invEl && invEl.checked ? "true" : "false");
      fd.append("invert_sign", invVal);
      try {
        const res = await api("/api/import/csv", { method: "POST", body: fd });
        showBanner(`Imported ${res.parsed_count} rows (${res.inserted} new, ${res.updated} updated).`);
        loadTransactions();
        loadOverview();
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("ruleForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/rules", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            pattern: document.getElementById("rulePattern").value,
            category: document.getElementById("ruleCategory").value,
            contractor_1099_eligible: document.getElementById("rule1099").checked,
            apply_existing: true,
          }),
        });
        document.getElementById("rulePattern").value = "";
        showBanner(`Rule saved; tagged ${res.rule.applied_count} transaction(s).`);
        loadRules();
        loadTransactions();
        loadOverview();
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    document.getElementById("receiptForm").addEventListener("submit", async (e) => {
      e.preventDefault();
      const file = document.getElementById("receiptFile").files[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      fd.append("title", document.getElementById("receiptTitle").value || "");
      fd.append("ocr_engine", document.getElementById("receiptEngine").value || "auto");
      try {
        await api("/api/receipts", { method: "POST", body: fd });
        document.getElementById("receiptTitle").value = "";
        showBanner("Receipt uploaded and parsed locally.");
        loadReceipts();
      } catch (err) {
        showBanner(err.message, true);
      }
    });

    await loadHealth();
    await loadCategories();
    await loadOverview();
  });
})();
