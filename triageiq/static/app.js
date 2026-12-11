const PRIORITIES = ["P1", "P2", "P3", "P4"];
const TEAMS = [
  "POS Support",
  "Hardware and Field",
  "Network and Security",
  "App Development",
  "Accounts",
  "Sales and Product",
];
const PRODUCTS = [
  "Restaurant POS",
  "AI POS / Retail POS",
  "ERP / CRM / CMS",
  "Mobile or Web App",
  "Networking",
  "CCTV",
  "Other",
];
const CATEGORIES = [
  "Software Bug",
  "Hardware Fault",
  "Connectivity",
  "Payments",
  "How-to",
  "Billing",
  "Feature Request",
  "Access and Licence",
  "Other",
];
const PAGE_SIZE = 25;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

async function readJson(response) {
  try {
    return await response.json();
  } catch {
    return {};
  }
}

function setupTicketForm() {
  const form = document.querySelector("#ticket-form");
  if (!form) return;
  const message = form.elements.message;
  const counter = document.querySelector("#char-count");
  const submitButton = document.querySelector("#submit-ticket");
  const formError = document.querySelector("#form-error");
  const result = document.querySelector("#ticket-result");
  let statusPollSequence = 0;

  message.addEventListener("input", () => {
    counter.textContent = `${message.value.length} / 2000`;
  });
  form.addEventListener("input", (event) => {
    if (event.target.name) {
      const error = document.querySelector(`[data-error="${event.target.name}"]`);
      if (error) error.textContent = "";
    }
  });
  document.querySelector("#new-ticket").addEventListener("click", () => {
    statusPollSequence += 1;
    result.hidden = true;
    form.hidden = false;
  });

  async function pollTicketStatus(ticketId, sequence) {
    const statusNode = document.querySelector("#result-status");
    const priorityNode = document.querySelector("#result-priority");
    const resultMessage = document.querySelector("#result-message");
    const deadline = Date.now() + 90000;

    while (sequence === statusPollSequence && Date.now() < deadline) {
      await new Promise((resolve) => window.setTimeout(resolve, 1000));
      if (sequence !== statusPollSequence) return;
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticketId)}/status`);
        const data = await readJson(response);
        if (!response.ok) throw new Error(data.error || "Could not check ticket status.");
        if (sequence !== statusPollSequence) return;
        if (data.status === "NEW") continue;

        statusNode.textContent = data.status || "TRIAGED";
        priorityNode.textContent = data.priority || "Manual review";
        resultMessage.textContent = data.status === "RESOLVED"
          ? "An automatic answer was sent. Reply to that message if you still need help."
          : data.status === "REPLIED"
            ? "A support reply has been sent."
            : "Ticket triaged. A support agent will review it.";
        return;
      } catch (error) {
        resultMessage.textContent =
          `Ticket submitted, but its status could not be checked: ${error.message}`;
        return;
      }
    }

    if (sequence === statusPollSequence) {
      resultMessage.textContent =
        "Ticket saved. Triage is taking longer than expected; your support team will review it.";
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    formError.hidden = true;
    document.querySelectorAll(".field-error").forEach((node) => { node.textContent = ""; });
    submitButton.disabled = true;
    submitButton.textContent = "Submitting…";
    const body = Object.fromEntries(new FormData(form).entries());
    body.whatsapp_opt_in = form.elements.whatsapp_opt_in.checked;
    try {
      const response = await fetch("/api/tickets", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await readJson(response);
      if (response.status === 422) {
        for (const [field, messages] of Object.entries(data.issues || {})) {
          const target = document.querySelector(`[data-error="${field}"]`);
          if (target) target.textContent = messages[0] || "Please check this field.";
        }
        formError.textContent = "Some fields need attention. Correct the highlighted fields and try again.";
        formError.hidden = false;
        return;
      }
      if (!response.ok && response.status !== 207) {
        formError.textContent = data.error || "Could not submit the ticket. Please try again.";
        formError.hidden = false;
        return;
      }
      document.querySelector("#result-id").textContent = String(data.id || "").slice(0, 8);
      const isPending = data.status === "NEW" && data.id !== "bot-detected";
      document.querySelector("#result-status").textContent = isPending ? "Triaging…" : data.status || "Received";
      document.querySelector("#result-priority").textContent = data.priority || "Pending";
      document.querySelector("#result-flag").hidden = !data.flagged && response.status !== 207;
      document.querySelector("#result-message").textContent = isPending
        ? "Your ticket was received. AI triage is in progress…"
        : data.auto_resolved
          ? "An automatic answer was sent. Reply to that message if you still need help."
          : "Our support team will review your ticket and get back to you.";
      form.reset();
      counter.textContent = "0 / 2000";
      form.hidden = true;
      result.hidden = false;
      if (isPending) {
        statusPollSequence += 1;
        void pollTicketStatus(data.id, statusPollSequence);
      }
      if (response.status === 207) {
        const warning = element("p", "notice notice-warning", data.error);
        result.prepend(warning);
      }
    } catch {
      formError.textContent = "Network error. Check your connection and try again.";
      formError.hidden = false;
    } finally {
      submitButton.disabled = false;
      submitButton.textContent = "Submit ticket";
    }
  });
}

function setupLogin() {
  const form = document.querySelector("#login-form");
  if (!form) return;
  const error = document.querySelector("#login-error");
  const button = document.querySelector("#login-button");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.hidden = true;
    button.disabled = true;
    button.textContent = "Signing in…";
    try {
      const response = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ passcode: form.elements.passcode.value }),
      });
      const data = await readJson(response);
      if (!response.ok) {
        error.textContent = data.error || "Sign-in failed.";
        error.hidden = false;
        return;
      }
      window.location.assign("/dashboard");
    } catch {
      error.textContent = "Network error. Try again.";
      error.hidden = false;
    } finally {
      button.disabled = false;
      button.textContent = "Sign in";
    }
  });
}

function setupDashboard() {
  const tableBody = document.querySelector("#ticket-rows");
  if (!tableBody) return;

  let page = 1;
  let total = 0;
  let selectedTicket = null;
  const filters = {
    status: document.querySelector("#filter-status"),
    priority: document.querySelector("#filter-priority"),
    team: document.querySelector("#filter-team"),
    product: document.querySelector("#filter-product"),
  };
  const detail = document.querySelector("#detail-content");
  const errorBox = document.querySelector("#dashboard-error");

  for (const [values, select] of [[TEAMS, filters.team], [PRODUCTS, filters.product]]) {
    for (const value of values) {
      const option = element("option", "", value);
      option.value = value;
      select.append(option);
    }
  }

  function showError(message) {
    errorBox.textContent = message;
    errorBox.hidden = !message;
  }

  function timeAgo(value) {
    const minutes = Math.max(0, Math.floor((Date.now() - new Date(value).getTime()) / 60000));
    if (minutes < 1) return "just now";
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    return hours < 24 ? `${hours}h ago` : `${Math.floor(hours / 24)}d ago`;
  }

  function slaCountdown(value) {
    const remaining = new Date(value).getTime() - Date.now();
    if (!Number.isFinite(remaining)) return "—";
    if (remaining <= 0) return `Breached ${Math.floor(Math.abs(remaining) / 60000)}m ago`;
    const minutes = Math.ceil(remaining / 60000);
    return minutes < 60 ? `Due in ${minutes}m` : `Due in ${Math.ceil(minutes / 60)}h`;
  }

  async function loadTickets() {
    showError("");
    const params = new URLSearchParams({ page: String(page), limit: String(PAGE_SIZE) });
    for (const [key, select] of Object.entries(filters)) {
      if (select.value) params.set(key, select.value);
    }
    try {
      const response = await fetch(`/api/tickets?${params}`);
      const data = await readJson(response);
      if (response.status === 401) {
        window.location.assign("/dashboard/login");
        return;
      }
      if (!response.ok) throw new Error(data.error || "Could not load tickets.");
      total = data.total;
      document.querySelector("#dashboard-count").textContent = `${total} total tickets`;
      document.querySelector("#page-label").textContent =
        `Page ${page} of ${Math.max(1, Math.ceil(total / PAGE_SIZE))}`;
      document.querySelector("#previous-page").disabled = page <= 1;
      document.querySelector("#next-page").disabled = page * PAGE_SIZE >= total;
      tableBody.replaceChildren();
      document.querySelector("#empty-tickets").hidden = data.tickets.length !== 0;
      for (const ticket of data.tickets) {
        const row = element("tr", ticket.id === selectedTicket?.id ? "selected" : "");
        row.addEventListener("click", () => {
          selectedTicket = ticket;
          renderDetail(ticket);
          for (const item of tableBody.children) item.classList.remove("selected");
          row.classList.add("selected");
        });
        const priority = element("span", `badge badge-${ticket.priority || "P4"}`, ticket.priority || "—");
        row.append(element("td"));
        row.lastElementChild.append(priority);
        row.append(element("td", "", ticket.status || "—"));
        const client = element("td");
        client.append(element("strong", "", ticket.client_name || "—"));
        if (ticket.outlet) client.append(element("div", "muted small", ticket.outlet));
        row.append(client);
        row.append(element("td", "", ticket.product || "—"));
        row.append(element("td", "", ticket.team || "—"));
        row.append(element("td", "muted", timeAgo(ticket.created_at)));
        tableBody.append(row);
      }
      document.querySelector("#dashboard-stats").replaceChildren(
        element("span", "stat", `Tickets: ${total}`),
        element("span", "stat", `P1 this page: ${data.tickets.filter((ticket) => ticket.priority === "P1").length}`),
        element("span", "stat", `Flagged: ${data.tickets.filter((ticket) => ticket.flagged).length}`),
      );
      if (selectedTicket) {
        const replacement = data.tickets.find((ticket) => ticket.id === selectedTicket.id);
        if (replacement) {
          selectedTicket = replacement;
          renderDetail(replacement);
        }
      }
    } catch (error) {
      showError(error.message || "Network error loading tickets.");
    }
  }

  async function loadRadar() {
    const radar = document.querySelector("#radar-list");
    try {
      const response = await fetch("/api/radar");
      const data = await readJson(response);
      if (response.status === 401) {
        window.location.assign("/dashboard/login");
        return;
      }
      if (!response.ok) throw new Error(data.error || "Incident Radar unavailable.");
      radar.replaceChildren();
      for (const cluster of data.clusters || []) {
        radar.append(element(
          "div",
          "radar-item",
          `Incident Radar: ${cluster.product} — ${cluster.ticket_count} tickets from ${cluster.outlet_count} outlets · ${cluster.issue_signature}`,
        ));
      }
    } catch (error) {
      radar.replaceChildren(element("div", "notice notice-error", error.message));
    }
  }

  async function loadInsights() {
    try {
      const [digestResponse, metricsResponse] = await Promise.all([
        fetch("/api/digest"),
        fetch("/api/metrics/accuracy"),
      ]);
      const [digestData, metricsData] = await Promise.all([
        readJson(digestResponse),
        readJson(metricsResponse),
      ]);
      if (digestResponse.status === 401 || metricsResponse.status === 401) {
        window.location.assign("/dashboard/login");
        return;
      }
      if (!digestResponse.ok) throw new Error(digestData.error || "Daily digest unavailable.");
      if (!metricsResponse.ok) throw new Error(metricsData.error || "Accuracy metrics unavailable.");

      const digestNode = document.querySelector("#daily-digest");
      const digest = digestData.digest;
      if (digest) {
        const summary = digest.summary || {};
        digestNode.textContent =
          `${digest.day}: ${summary.tickets || 0} tickets · ${summary.open_tickets || 0} open · ` +
          `${summary.p1_tickets || 0} P1 · ${summary.sla_breaches || 0} SLA breaches · ` +
          `${summary.auto_replies || 0} auto-replies · ${summary.auto_resolutions || 0} auto-resolutions`;
      } else {
        digestNode.textContent = "No daily digest has been generated yet.";
      }

      const metrics = metricsData;
      const agreement = metrics.agreement_rate == null
        ? "Not enough reviewed data"
        : `${Math.round(metrics.agreement_rate * 100)}%`;
      const overridden = Object.entries(metrics.fields || {})
        .filter(([, value]) => value.reviewed)
        .map(([field, value]) => `${field}: ${value.overridden}/${value.reviewed} changed`)
        .join(" · ");
      document.querySelector("#accuracy-metrics").textContent =
        `${agreement} agreement across ${metrics.tickets_reviewed || 0} reviewed tickets` +
        (overridden ? ` · ${overridden}` : "");
    } catch (error) {
      document.querySelector("#daily-digest").textContent =
        error.message || "Could not load dashboard insights.";
      document.querySelector("#accuracy-metrics").textContent =
        error.message || "Could not load dashboard insights.";
    }
  }

  function addSection(parent, title, content) {
    const section = element("section", "detail-section");
    section.append(element("h3", "", title));
    if (content) section.append(content);
    parent.append(section);
    return section;
  }

  function renderDetail(ticket) {
    document.querySelector("#detail-empty").hidden = true;
    detail.hidden = false;
    detail.replaceChildren();
    const header = element("header", "detail-head");
    header.append(element("span", `badge badge-${ticket.priority || "P4"}`, ticket.priority || "—"));
    header.append(element("span", "badge", ticket.status || "—"));
    if (ticket.sentiment) header.append(element("span", "badge", `Sentiment: ${ticket.sentiment}`));
    if (ticket.needs_human_now) {
      header.append(element("span", "badge badge-P1", "Human review now"));
    }
    if (ticket.sla_breached) {
      header.append(element("span", "badge badge-P1", "SLA breached"));
    } else if (ticket.sla_warning) {
      header.append(element("span", "badge badge-P2", "SLA near"));
    }
    if (ticket.duplicate_of) {
      header.append(element("span", "badge", `Duplicate of ${ticket.duplicate_of.slice(0, 8)}`));
    }
    header.append(element("h2", "", ticket.client_name || "—"));
    header.append(element("p", "", `${ticket.client_email || ""}${ticket.outlet ? ` · ${ticket.outlet}` : ""}`));
    header.append(element("p", "muted small", new Date(ticket.created_at).toLocaleString()));
    if (ticket.client_phone) header.append(element("p", "muted small", ticket.client_phone));
    detail.append(header);

    const body = element("div", "detail-body");
    const message = element("p", "detail-message", ticket.message || "");
    addSection(body, "Client message", message);
    const info = element("div", "detail-grid");
    for (const [label, value] of [
      ["Product", ticket.product],
      ["Category", ticket.category],
      ["Language", ticket.language],
      ["Scope", ticket.scope?.replaceAll("_", " ")],
      ["Confidence", ticket.confidence == null ? "—" : `${Math.round(ticket.confidence * 100)}%`],
      ["Business blocking", ticket.business_blocking ? "Yes" : "No"],
      ["Sentiment", ticket.sentiment],
      ["Needs human now", ticket.needs_human_now ? "Yes" : "No"],
      ["Duplicate of", ticket.duplicate_of],
      ["Auto reply", ticket.auto_replied ? "Sent" : "No"],
      ["Reply delivery", ticket.reply_delivery_status || (ticket.reply_sent_at ? "Sent" : "Not sent")],
      ["SLA due", ticket.sla_due_at
        ? `${slaCountdown(ticket.sla_due_at)} · ${new Date(ticket.sla_due_at).toLocaleString()}`
        : "—"],
    ]) {
      const item = element("div");
      item.append(element("span", "", label), element("strong", "", value || "—"));
      info.append(item);
    }
    addSection(body, "Triage details", info);
    if (ticket.reason) addSection(body, "Reason", element("p", "muted", ticket.reason));
    if (Array.isArray(ticket.matched_kb_articles) && ticket.matched_kb_articles.length) {
      const articleList = element("ul", "kb-match-list");
      for (const article of ticket.matched_kb_articles) {
        const item = element("li");
        item.append(element("strong", "", `${article.id}: ${article.title}`));
        item.append(element("p", "muted small", article.steps));
        articleList.append(item);
      }
      addSection(body, "Matched knowledge articles", articleList);
    }

    const controlsSection = addSection(body, "Agent controls");
    const controls = element("div", "detail-controls");
    for (const [label, values, field, current] of [
      ["Priority", PRIORITIES, "priority", ticket.priority || "P4"],
      ["Team", TEAMS, "team", ticket.team || TEAMS[0]],
      ["Product", PRODUCTS, "product", ticket.product || PRODUCTS[0]],
      ["Category", CATEGORIES, "category", ticket.category || CATEGORIES[CATEGORIES.length - 1]],
    ]) {
      const wrapper = element("div");
      wrapper.append(element("label", "", label));
      const select = document.createElement("select");
      for (const value of values) {
        const option = element("option", "", value);
        option.value = value;
        select.append(option);
      }
      select.value = current;
      select.addEventListener("change", async () => {
        const updated = await patchTicket(ticket.id, { [field]: select.value });
        if (updated) {
          selectedTicket = updated;
          renderDetail(updated);
          await loadTickets();
          await loadInsights();
        }
      });
      wrapper.append(select);
      controls.append(wrapper);
    }
    controlsSection.append(controls);
    const allFieldsReviewed = ["reply", "team", "priority", "product", "category"]
      .every((field) => ticket.agent_review?.[field]);
    const review = element(
      "button",
      "button button-secondary button-small",
      allFieldsReviewed ? "Triage reviewed" : "Mark triage reviewed",
    );
    review.type = "button";
    review.disabled = allFieldsReviewed;
    review.addEventListener("click", async () => {
      try {
        const response = await fetch(`/api/tickets/${encodeURIComponent(ticket.id)}/review`, {
          method: "POST",
        });
        const data = await readJson(response);
        if (response.status === 401) {
          window.location.assign("/dashboard/login");
          return;
        }
        if (!response.ok) throw new Error(data.error || "Could not record review.");
        selectedTicket = data.ticket;
        renderDetail(data.ticket);
        await loadInsights();
      } catch (error) {
        showError(error.message || "Could not record review.");
      }
    });
    controlsSection.append(review);
    const flag = element("button", "button button-quiet button-small", ticket.flagged ? "Remove review flag" : "Flag for review");
    flag.type = "button";
    flag.addEventListener("click", async () => {
      const updated = await patchTicket(ticket.id, { flagged: !ticket.flagged });
      if (updated) {
        selectedTicket = updated;
        renderDetail(updated);
        await loadTickets();
        await loadInsights();
      }
    });
    controlsSection.append(flag);

    const reply = document.createElement("textarea");
    reply.value = ticket.final_reply || ticket.suggested_reply || "";
    const replyLocked = ["REPLIED", "RESOLVED"].includes(ticket.status);
    reply.disabled = replyLocked;
    addSection(body, replyLocked ? "Approved reply" : "Draft reply", reply);
    detail.append(body);
    const footer = element("div", "detail-footer");
    if (!replyLocked) {
      const approve = element("button", "button button-primary button-wide", "Approve & send reply");
      approve.type = "button";
      approve.disabled = !reply.value.trim();
      reply.addEventListener("input", () => { approve.disabled = !reply.value.trim(); });
      approve.addEventListener("click", async () => {
        const updated = await patchTicket(ticket.id, { final_reply: reply.value, status: "REPLIED" });
        if (updated) {
          selectedTicket = updated;
          renderDetail(updated);
          await loadTickets();
        }
      });
      footer.append(approve);
    }
    detail.append(footer);
  }

  async function patchTicket(id, changes) {
    try {
      const response = await fetch(`/api/tickets/${encodeURIComponent(id)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(changes),
      });
      const data = await readJson(response);
      if (response.status === 401) {
        window.location.assign("/dashboard/login");
        return null;
      }
      if (!response.ok) throw new Error(data.error || "Could not update ticket.");
      showError("");
      return data.ticket;
    } catch (error) {
      showError(error.message || "Network error updating ticket.");
      return null;
    }
  }

  for (const select of Object.values(filters)) {
    select.addEventListener("change", () => {
      page = 1;
      selectedTicket = null;
      document.querySelector("#detail-empty").hidden = false;
      detail.hidden = true;
      loadTickets();
    });
  }
  document.querySelector("#clear-filters").addEventListener("click", () => {
    for (const select of Object.values(filters)) select.value = "";
    page = 1;
    selectedTicket = null;
    document.querySelector("#detail-empty").hidden = false;
    detail.hidden = true;
    loadTickets();
  });
  document.querySelector("#previous-page").addEventListener("click", () => {
    if (page > 1) { page -= 1; loadTickets(); }
  });
  document.querySelector("#next-page").addEventListener("click", () => {
    if (page * PAGE_SIZE < total) { page += 1; loadTickets(); }
  });
  document.querySelector("#refresh-tickets").addEventListener("click", () => {
    loadTickets();
    loadRadar();
    loadInsights();
  });
  document.querySelector("#logout").addEventListener("click", async () => {
    await fetch("/api/auth/login", { method: "DELETE" });
    window.location.assign("/dashboard/login");
  });
  loadTickets();
  loadRadar();
  loadInsights();
  window.setInterval(() => { loadTickets(); loadRadar(); loadInsights(); }, 30000);
}

setupTicketForm();
setupLogin();
setupDashboard();
