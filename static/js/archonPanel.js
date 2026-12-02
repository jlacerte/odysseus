// static/js/archonPanel.js
//
// Archon status panel: admin-only sidebar entry that shows Archon workflow
// status by polling the read-only API.

import { loadAuthStatus } from './authStatus.js';

let _panelOpen = false;
let _statusTimer = null;
let _badgeTimer = null;
let _logView = null; // { runId } when viewing a log
let _prStatuses = {};

// ---------------------------------------------------------------------------
// Admin visibility
// ---------------------------------------------------------------------------

async function _initAdminVisibility() {
  try {
    const status = await loadAuthStatus();
    const isAdmin = status && (status.is_admin === true || status.can_manage_settings === true);
    if (!isAdmin) return;
    const btn = document.getElementById('tool-archon-btn');
    if (btn) btn.style.display = '';
    const rail = document.getElementById('rail-archon');
    if (rail) rail.style.display = '';
    _startBadgePolling();
  } catch (_) { /* auth not available */ }
}

// ---------------------------------------------------------------------------
// Badge (mirrors cookbookRunning.js pattern)
// ---------------------------------------------------------------------------

function _showArchonNotif(isError = false, isReview = false) {
  const dot = document.getElementById('archon-notif-dot');
  if (dot) {
    dot.style.display = '';
    dot.classList.toggle('archon-notif-error', isError);
    dot.classList.toggle('archon-notif-review', isReview);
  }
  const btn = document.getElementById('tool-archon-btn');
  if (btn) { btn.style.opacity = '1'; btn.classList.add('archon-notif-active'); }
  const railBtn = document.getElementById('rail-archon');
  if (railBtn) {
    railBtn.classList.remove('rail-notify-success', 'rail-notify-error');
    railBtn.classList.add('rail-notify', isError ? 'rail-notify-error' : 'rail-notify-success', 'archon-notif-active');
  }
  if (window._syncRailDynamic) window._syncRailDynamic();
}

function _clearArchonNotif() {
  const dot = document.getElementById('archon-notif-dot');
  if (dot) dot.style.display = 'none';
  const btn = document.getElementById('tool-archon-btn');
  if (btn) { btn.style.opacity = ''; btn.classList.remove('archon-notif-active'); }
  const railBtn = document.getElementById('rail-archon');
  if (railBtn) {
    railBtn.classList.remove('rail-notify', 'rail-notify-success', 'rail-notify-error', 'archon-notif-active');
  }
  if (window._syncRailDynamic) window._syncRailDynamic();
}

// ---------------------------------------------------------------------------
// Badge polling (panel closed)
// ---------------------------------------------------------------------------

function _startBadgePolling() {
  if (_badgeTimer) return;
  _pollBadge();
  _badgeTimer = setInterval(_pollBadge, 30000);
}

function _stopBadgePolling() {
  if (_badgeTimer) { clearInterval(_badgeTimer); _badgeTimer = null; }
}

async function _pollBadge() {
  if (_panelOpen) return;
  try {
    const r = await fetch('/api/archon/badge', { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    if (d.pending_badge === 'error') _showArchonNotif(true);
    else if (d.pending_badge === 'review_ready') _showArchonNotif(false, true);
    else if (d.pending_badge === 'success') _showArchonNotif(false);
  } catch (_) { /* ignore */ }
}

// ---------------------------------------------------------------------------
// Time helpers
// ---------------------------------------------------------------------------

function _relativeTime(tsStr) {
  if (!tsStr) return '';
  const ts = new Date(tsStr.replace(' ', 'T') + 'Z');
  const diff = (Date.now() - ts.getTime()) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return Math.floor(diff / 60) + ' min ago';
  if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
  if (diff < 172800) return 'yesterday';
  return Math.floor(diff / 86400) + 'd ago';
}

function _duration(seconds) {
  if (seconds == null) return '';
  if (seconds < 60) return seconds + 's';
  const m = Math.floor(seconds / 60);
  if (m < 60) return m + ' min';
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return rm ? h + 'h ' + rm + ' min' : h + 'h';
}

// ---------------------------------------------------------------------------
// XSS-safe text helper
// ---------------------------------------------------------------------------

function _text(tag, content, className) {
  const el = document.createElement(tag);
  el.textContent = content || '';
  if (className) el.className = className;
  return el;
}

// ---------------------------------------------------------------------------
// Panel open/close
// ---------------------------------------------------------------------------

function _openPanel() {
  if (_panelOpen) { _closePanel(); return; }
  _panelOpen = true;
  _logView = null;

  // Clear badge
  fetch('/api/archon/badge/clear', { method: 'POST', credentials: 'same-origin' }).catch(() => {});
  _clearArchonNotif();

  const panel = document.createElement('div');
  panel.className = 'archon-panel';
  panel.id = 'archon-panel';

  const header = document.createElement('div');
  header.className = 'archon-panel-header';
  const h3 = document.createElement('h3');
  h3.textContent = 'Archon';
  const closeBtn = document.createElement('button');
  closeBtn.className = 'archon-panel-close';
  closeBtn.textContent = '\u2715';
  closeBtn.onclick = _closePanel;
  header.appendChild(h3);
  header.appendChild(closeBtn);

  const body = document.createElement('div');
  body.className = 'archon-panel-body';
  body.id = 'archon-panel-body';
  body.innerHTML = '<div class="archon-empty">Loading...</div>';

  panel.appendChild(header);
  panel.appendChild(body);
  document.body.appendChild(panel);

  _fetchStatus();
  _statusTimer = setInterval(_fetchStatus, 5000);
}

function _closePanel() {
  _panelOpen = false;
  _logView = null;
  if (_statusTimer) { clearInterval(_statusTimer); _statusTimer = null; }
  const panel = document.getElementById('archon-panel');
  if (panel) panel.remove();
}

// ---------------------------------------------------------------------------
// Status rendering
// ---------------------------------------------------------------------------

async function _fetchStatus() {
  if (!_panelOpen) return;
  if (_logView) { await _fetchLog(_logView.runId); return; }
  try {
    const r = await fetch('/api/archon/status', { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    // Fetch PR statuses (best effort, non-blocking on failure)
    try {
      const pr = await fetch('/api/archon/pr-status', { credentials: 'same-origin' });
      if (pr.ok) {
        const pd = await pr.json();
        _prStatuses = (pd && pd.pr_statuses) || {};
      }
    } catch (_e) { /* PR status fetch is optional */ }
    _renderStatus(d);
  } catch (_) { /* ignore */ }
}

function _renderStatus(data) {
  const body = document.getElementById('archon-panel-body');
  if (!body) return;
  body.innerHTML = '';

  const gs = data.global_status || 'unknown';

  // Global indicator
  const statusDiv = document.createElement('div');
  statusDiv.className = 'archon-global-status';
  const dot = document.createElement('span');
  dot.className = 'archon-status-dot';
  if (gs === 'active') dot.classList.add('active');
  else if (gs === 'idle') dot.classList.add('idle');
  else dot.classList.add('error');
  statusDiv.appendChild(dot);
  const label = document.createElement('span');
  label.textContent = gs;
  statusDiv.appendChild(label);
  body.appendChild(statusDiv);

  if (gs === 'not_found' || gs === 'unreadable' || gs === 'unrecognized_schema') {
    const msg = _text('div', data.error || gs, 'archon-empty');
    body.appendChild(msg);
    return;
  }

  // Active runs
  const activeRuns = data.active_runs || [];
  if (activeRuns.length > 0) {
    body.appendChild(_text('div', 'Running', 'archon-section-title'));
    for (const run of activeRuns) {
      body.appendChild(_renderRunCard(run));
    }
  }

  // Recent runs
  const recentRuns = data.recent_runs || [];
  if (recentRuns.length > 0) {
    body.appendChild(_text('div', 'Recent', 'archon-section-title'));
    for (const run of recentRuns) {
      body.appendChild(_renderRecentItem(run));
    }
  }

  if (activeRuns.length === 0 && recentRuns.length === 0) {
    body.appendChild(_text('div', 'No workflow runs found.', 'archon-empty'));
  }
}

function _renderRunCard(run) {
  const card = document.createElement('div');
  card.className = 'archon-run-card';
  card.onclick = () => { _logView = { runId: run.id }; _fetchLog(run.id); };

  const title = _text('div', run.title + (run.issue_number ? ' #' + run.issue_number : ''), 'archon-run-title');
  card.appendChild(title);

  const parts = [run.codebase_name, run.branch, run.workflow_name].filter(Boolean);
  if (parts.length) {
    card.appendChild(_text('div', parts.join(' \u00B7 '), 'archon-run-meta'));
  }

  if (run.total_steps != null) {
    card.appendChild(_text('div', run.completed_nodes + '/' + run.total_steps + ' nodes', 'archon-run-meta'));
  }

  if (run.running_nodes && run.running_nodes.length > 0) {
    card.appendChild(_text('div', run.running_nodes.join(', ') + ' running', 'archon-run-nodes'));
  }

  if (run.is_stale) {
    card.appendChild(_text('div', 'no news since ' + _relativeTime(run.last_activity_at), 'archon-run-stale'));
  } else {
    card.appendChild(_text('div', 'since ' + _relativeTime(run.started_at), 'archon-run-meta'));
  }

  if (run.last_action) {
    const actText = '-> ' + run.last_action.tool + ' ' + run.last_action.summary + '  ' + _relativeTime(run.last_action.at);
    card.appendChild(_text('div', actText, 'archon-run-action'));
  }

  const prLine = _renderPrLine(run);
  if (prLine) card.appendChild(prLine);

  return card;
}

function _renderRecentItem(run) {
  const item = document.createElement('div');
  item.className = 'archon-recent-item';
  item.style.cursor = 'pointer';
  item.onclick = () => { _logView = { runId: run.id }; _fetchLog(run.id); };

  const statusMap = { completed: ['[ok]', 'ok'], failed: ['[x]', 'fail'], cancelled: ['[--]', 'cancel'] };
  const [icon, cls] = statusMap[run.status] || ['[?]', ''];
  item.appendChild(_text('span', icon, 'archon-recent-status ' + cls));

  item.appendChild(_text('span', run.title, 'archon-recent-title'));

  const timeStr = _relativeTime(run.completed_at) + (run.duration_seconds != null ? ' \u00B7 ' + _duration(run.duration_seconds) : '');
  item.appendChild(_text('span', timeStr, 'archon-recent-time'));

  const prLine = _renderPrLine(run);
  if (prLine) {
    const wrapper = document.createElement('div');
    wrapper.className = 'archon-recent-item-wrap';
    wrapper.appendChild(item);
    wrapper.appendChild(prLine);
    return wrapper;
  }

  return item;
}

// ---------------------------------------------------------------------------
// PR status line
// ---------------------------------------------------------------------------

function _renderPrLine(run) {
  const pr = _prStatuses[run.id];
  if (!pr) return null;
  const line = document.createElement('a');
  line.className = 'archon-pr-line';
  line.href = pr.pr_url;
  line.target = '_blank';
  line.rel = 'noopener';
  line.onclick = function(e) { e.stopPropagation(); };

  const prState = pr.pr_state;
  let text;
  let iconText;
  let iconCls;
  if (prState === 'merged') {
    iconText = '[--]'; iconCls = 'unknown';
    text = 'PR #' + pr.pr_number + ' merged';
    line.classList.add('pr-merged');
  } else if (prState === 'closed') {
    iconText = '[--]'; iconCls = 'unknown';
    text = 'PR #' + pr.pr_number + ' closed';
    line.classList.add('pr-closed');
  } else if (pr.checks_state === 'passed') {
    iconText = '[ok]'; iconCls = 'passed';
    text = 'PR #' + pr.pr_number + ' checks passed - ready for review';
    line.classList.add('pr-passed');
  } else if (pr.checks_state === 'failed') {
    iconText = '[x]'; iconCls = 'failed';
    text = 'PR #' + pr.pr_number + ' checks failed (' + (pr.checks_total - pr.checks_passed) + ')';
    line.classList.add('pr-failed');
  } else {
    iconText = '[~]'; iconCls = 'running';
    text = 'PR #' + pr.pr_number + ' checks running (' + pr.checks_passed + '/' + pr.checks_total + ')';
    line.classList.add('pr-running');
  }
  line.appendChild(_text('span', iconText + ' ', 'archon-pr-icon ' + iconCls));
  line.appendChild(document.createTextNode(text));
  return line;
}

// ---------------------------------------------------------------------------
// Log view
// ---------------------------------------------------------------------------

async function _fetchLog(runId) {
  const body = document.getElementById('archon-panel-body');
  if (!body) return;
  try {
    const r = await fetch('/api/archon/log/' + encodeURIComponent(runId), { credentials: 'same-origin' });
    if (!r.ok) return;
    const d = await r.json();
    _renderLog(d.events || [], runId);
  } catch (_) { /* ignore */ }
}

function _renderLog(events, runId) {
  const body = document.getElementById('archon-panel-body');
  if (!body) return;
  body.innerHTML = '';

  const back = document.createElement('button');
  back.className = 'archon-log-back';
  back.textContent = '\u2190 Back';
  back.onclick = () => { _logView = null; _fetchStatus(); };
  body.appendChild(back);

  body.appendChild(_text('div', 'Log: ' + runId.substring(0, 8), 'archon-section-title'));

  if (events.length === 0) {
    body.appendChild(_text('div', 'No events found.', 'archon-empty'));
    return;
  }

  for (const ev of events) {
    const entry = document.createElement('div');
    entry.className = 'archon-log-entry';

    const tsSpan = document.createElement('span');
    tsSpan.className = 'ts';
    const tsText = (ev.created_at || '').substring(11, 19);
    tsSpan.textContent = tsText + ' ';
    entry.appendChild(tsSpan);

    const rest = ev.event_type + (ev.step_name ? ': ' + ev.step_name : '');
    entry.appendChild(document.createTextNode(rest));
    body.appendChild(entry);
  }
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------

function _init() {
  const sidebarBtn = document.getElementById('tool-archon-btn');
  if (sidebarBtn) sidebarBtn.addEventListener('click', _openPanel);
  const railBtn = document.getElementById('rail-archon');
  if (railBtn) railBtn.addEventListener('click', _openPanel);
  _initAdminVisibility();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', _init);
} else {
  _init();
}
