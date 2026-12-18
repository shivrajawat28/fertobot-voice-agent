/**
 * FertoBot AI Agronomist — Frontend Controller
 * Supports:
 * - Pre-send live Web Speech API voice transcript preview + immediate user bubble
 * - SSE token-by-token streaming agent replies (/api/v1/agent/stream) & progressive voice reply streaming
 * - 2-step pesticide spray pump confirmation + duration timer with live countdown badge
 * - Tank load sensor auto-cutoff alert + voice audio playback
 */

const state = {
  farms: [],
  currentFarmId: 'farm-01',
  currentFarmerId: 'farmer-001',
  zones: [],
  currentZoneId: null,
  autoPlayAudio: true,
  turnCount: 0,
  isBusy: false,
  isRecording: false,
  mediaRecorder: null,
  mediaStream: null,
  speechRecognition: null,
  finalTranscript: '',
  interimTranscript: '',
  liveTranscript: '',
  audioChunks: [],
  activeAudioElement: null,
  pumpEndTimes: {},
  countdownRefreshPending: false,
};

const el = {
  telemetryStatusText: document.getElementById('telemetry-status-text'),
  pumpRelayBadge: document.getElementById('pump-relay-badge'),
  pumpRelayText: document.getElementById('pump-relay-text'),
  quotaPill: document.getElementById('quota-pill'),
  quotaText: document.getElementById('quota-text'),
  tankEmergencyBanner: document.getElementById('tank-emergency-banner'),
  tankEmergencyText: document.getElementById('tank-emergency-text'),
  resetTankBtn: document.getElementById('reset-tank-btn'),
  farmSelect: document.getElementById('farm-select'),
  zoneSelect: document.getElementById('zone-select'),
  languageSelect: document.getElementById('language-select'),
  audioToggleBtn: document.getElementById('audio-toggle-btn'),
  audioToggleLabel: document.getElementById('audio-toggle-label'),
  clearChatBtn: document.getElementById('clear-chat-btn'),
  activeFarmLocation: document.getElementById('active-farm-location'),

  cardMoistureVal: document.getElementById('card-moisture-val'),
  cardMoistureStatus: document.getElementById('card-moisture-status'),
  cardTempVal: document.getElementById('card-temp-val'),
  cardTempStatus: document.getElementById('card-temp-status'),
  cardSoilType: document.getElementById('card-soil-type'),
  cardPhVal: document.getElementById('card-ph-val'),
  cardNpkVal: document.getElementById('card-npk-val'),
  cardSecurityIconBox: document.getElementById('card-security-icon-box'),
  cardAlertBadge: document.getElementById('card-alert-badge'),
  cardPumpBadge: document.getElementById('card-pump-badge'),
  cardTankBadge: document.getElementById('card-tank-badge'),
  simulateEmptyTankBtn: document.getElementById('simulate-empty-tank-btn'),

  suggestionChips: document.getElementById('suggestion-chips'),
  chatMessages: document.getElementById('chat-messages'),
  emptyState: document.getElementById('empty-state'),
  turnCounter: document.getElementById('turn-counter'),
  chatForm: document.getElementById('chat-form'),
  chatInput: document.getElementById('chat-input'),
  micBtn: document.getElementById('mic-btn'),
  sendBtn: document.getElementById('send-btn'),
  voicePreviewBox: document.getElementById('voice-preview-box'),
  liveTranscriptText: document.getElementById('live-transcript-text'),
};

function getSelectedLanguageHint() {
  const val = el.languageSelect.value;
  if (val === 'auto') return null;
  return val === 'hinglish' ? 'hi-IN' : val;
}

function formatCountdown(sec) {
  const s = Math.max(0, Math.floor(sec));
  const mm = String(Math.floor(s / 60)).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return `${mm}:${ss}`;
}

function playBase64Wav(base64Str, format = 'wav') {
  if (!base64Str) return;
  try {
    if (state.activeAudioElement) {
      state.activeAudioElement.pause();
      state.activeAudioElement = null;
    }
    const audio = new Audio(`data:audio/${format};base64,${base64Str}`);
    state.activeAudioElement = audio;
    audio.play().catch(() => {
      // Browser autoplay policy may block until user interacts
    });
  } catch (err) {
    console.warn('Audio playback failed:', err);
  }
}

async function fetchFarms() {
  const resp = await fetch('/api/v1/farms');
  if (!resp.ok) throw new Error('Failed to load farms');
  const data = await resp.json();
  state.farms = data.farms || [];

  el.farmSelect.innerHTML = '';
  for (const farm of state.farms) {
    const opt = document.createElement('option');
    opt.value = farm.id;
    opt.textContent = `${farm.name} (${farm.id})`;
    opt.className = 'bg-[#111c1a]';
    el.farmSelect.appendChild(opt);
  }

  if (state.farms.length > 0) {
    const active = state.farms.find((f) => f.id === state.currentFarmId) || state.farms[0];
    state.currentFarmId = active.id;
    state.currentFarmerId = active.farmer_id;
    el.farmSelect.value = active.id;
  }
}

async function fetchFarmStatus() {
  const resp = await fetch(`/api/v1/farms/${encodeURIComponent(state.currentFarmId)}/status`);
  if (!resp.ok) throw new Error('Failed to load farm telemetry');
  const data = await resp.json();

  if (data.farm) {
    state.currentFarmerId = data.farm.farmer_id;
    el.activeFarmLocation.textContent = `${data.farm.name} • ${data.farm.location_name}`;
  }

  state.zones = data.zones || [];
  state.pumpEndTimes = {};
  state.countdownRefreshPending = false;
  for (const z of state.zones) {
    if (z.pump_state === 'ON' && z.pump_remaining_sec > 0) {
      state.pumpEndTimes[z.zone_id] = Date.now() + z.pump_remaining_sec * 1000;
    }
  }

  el.telemetryStatusText.textContent = `Soil Telemetry: Live (${state.zones.length} Zones Active)`;

  const prevZone = state.currentZoneId;
  el.zoneSelect.innerHTML = '';
  for (const z of state.zones) {
    const opt = document.createElement('option');
    opt.value = z.zone_id;
    opt.textContent = `${z.zone_id} (${z.soil_type})`;
    opt.className = 'bg-[#111c1a]';
    el.zoneSelect.appendChild(opt);
  }

  const matchedZone = state.zones.find((z) => z.zone_id === prevZone) || state.zones[0];
  state.currentZoneId = matchedZone ? matchedZone.zone_id : null;
  if (state.currentZoneId) {
    el.zoneSelect.value = state.currentZoneId;
  }

  renderZoneCards();
  updatePumpRelayHeader();
}

function getZoneRemainingSec(zone) {
  if (!zone || zone.pump_state !== 'ON') return 0;
  const endMs = state.pumpEndTimes[zone.zone_id];
  if (!endMs) return zone.pump_remaining_sec || 0;
  return Math.max(0, Math.ceil((endMs - Date.now()) / 1000));
}

function updatePumpRelayHeader() {
  const activePumpZone = state.zones.find((z) => z.pump_state === 'ON');
  if (activePumpZone) {
    const rem = getZoneRemainingSec(activePumpZone);
    const timerTag = rem > 0 ? ` • ${formatCountdown(rem)}` : '';
    el.pumpRelayText.textContent = `Pump Relay: ON (${activePumpZone.zone_id}${timerTag})`;
    el.pumpRelayBadge.className =
      'inline-flex items-center gap-2 rounded-full border border-emerald-400/50 bg-emerald-500/20 px-3 py-1 font-semibold text-emerald-200';
  } else {
    el.pumpRelayText.textContent = 'Pump Relay: Ready / Armed';
    el.pumpRelayBadge.className =
      'inline-flex items-center gap-2 rounded-full border border-teal-500/30 bg-teal-500/10 px-3 py-1 font-medium text-teal-300';
  }
}

function renderZoneCards() {
  const zone = state.zones.find((z) => z.zone_id === state.currentZoneId);
  if (!zone) {
    el.cardMoistureVal.textContent = '--%';
    el.cardMoistureStatus.textContent = 'No sensor data';
    el.cardTempVal.textContent = '--°C';
    el.cardTempStatus.textContent = '--';
    el.cardPhVal.textContent = 'pH --';
    el.cardNpkVal.textContent = 'N: -- P: -- K: --';
    el.cardAlertBadge.textContent = 'Offline';
    el.cardPumpBadge.textContent = 'Pump: --';
    el.cardTankBadge.textContent = 'टैंक: -- kg';
    return;
  }

  el.cardMoistureVal.textContent = `${Number(zone.moisture_pct).toFixed(1)}%`;
  if (zone.moisture_pct < 35) {
    el.cardMoistureStatus.textContent = `${zone.zone_id} • कम - सिंचाई आवश्यक`;
    el.cardMoistureStatus.className = 'text-xs font-medium text-amber-400';
  } else {
    el.cardMoistureStatus.textContent = `${zone.zone_id} • अनुकूल`;
    el.cardMoistureStatus.className = 'text-xs font-medium text-emerald-400';
  }

  el.cardTempVal.textContent = `${Number(zone.temperature_c).toFixed(1)}°C`;
  if (zone.temperature_c >= 34) {
    el.cardTempStatus.textContent = 'उच्च तापमान';
    el.cardTempStatus.className = 'text-xs font-medium text-amber-400';
  } else if (zone.temperature_c <= 14) {
    el.cardTempStatus.textContent = 'कम तापमान';
    el.cardTempStatus.className = 'text-xs font-medium text-sky-400';
  } else {
    el.cardTempStatus.textContent = 'अनुकूल';
    el.cardTempStatus.className = 'text-xs font-medium text-emerald-400';
  }

  el.cardSoilType.textContent = `(${zone.soil_type})`;
  el.cardPhVal.textContent = `pH ${Number(zone.ph).toFixed(1)}`;
  el.cardNpkVal.textContent = `N:${Math.round(zone.nitrogen)} P:${Math.round(zone.phosphorus)} K:${Math.round(zone.potassium)}`;

  if (zone.animal_intrusion_detected) {
    const animal = zone.animal_type || 'Animal';
    el.cardAlertBadge.textContent = `⚠ ${animal} अलर्ट`;
    el.cardAlertBadge.className =
      'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-rose-500/20 text-rose-300 border border-rose-500/40';
    el.cardSecurityIconBox.className =
      'h-11 w-11 rounded-xl bg-rose-500/15 border border-rose-500/35 flex items-center justify-center shrink-0 text-rose-400';
  } else {
    el.cardAlertBadge.textContent = 'सुरक्षित';
    el.cardAlertBadge.className =
      'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-emerald-500/15 text-emerald-300 border border-emerald-500/30';
    el.cardSecurityIconBox.className =
      'h-11 w-11 rounded-xl bg-emerald-500/15 border border-emerald-500/30 flex items-center justify-center shrink-0 text-emerald-400';
  }

  const isPumpOn = zone.pump_state === 'ON';
  const remSec = getZoneRemainingSec(zone);
  el.cardPumpBadge.textContent = isPumpOn
    ? `Pump: ON${remSec > 0 ? ` • ${formatCountdown(remSec)}` : ''}`
    : 'Pump: OFF';
  el.cardPumpBadge.className = isPumpOn
    ? 'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-emerald-500/25 text-emerald-200 border border-emerald-400/50'
    : 'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-slate-800 text-slate-300 border border-slate-700';

  const weight = Number(zone.tank_weight_kg ?? 18.5).toFixed(1);
  if (zone.tank_empty) {
    el.cardTankBadge.textContent = `टैंक: ${weight} kg (खाली!)`;
    el.cardTankBadge.className =
      'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-rose-500/20 text-rose-300 border border-rose-500/40';
    el.tankEmergencyBanner.classList.remove('hidden');
  } else {
    el.cardTankBadge.textContent = `टैंक: ${weight} kg`;
    el.cardTankBadge.className =
      'inline-flex items-center rounded-md px-2 py-0.5 text-xs font-semibold bg-emerald-500/10 text-emerald-300 border border-emerald-500/30';
    el.tankEmergencyBanner.classList.add('hidden');
  }
}

setInterval(() => {
  const activeZone = state.zones.find((z) => z.pump_state === 'ON');
  if (!activeZone) return;
  const rem = getZoneRemainingSec(activeZone);
  renderZoneCards();
  updatePumpRelayHeader();
  if (rem <= 0 && !state.countdownRefreshPending) {
    state.countdownRefreshPending = true;
    setTimeout(() => fetchFarmStatus(), 800);
  }
}, 1000);

async function fetchQuota() {
  const resp = await fetch(`/api/v1/farmers/${encodeURIComponent(state.currentFarmerId)}/usage`);
  if (!resp.ok) return;
  const data = await resp.json();
  updateQuotaPill(data.remaining_chars, data.daily_char_limit, data.quota_exceeded);
}

function updateQuotaPill(remaining, limit, exceeded) {
  if (exceeded || remaining <= 0) {
    el.quotaText.textContent = `Quota: 0 / ${limit} chars left (Limit Reached)`;
    el.quotaPill.className =
      'inline-flex items-center gap-1.5 rounded-full border border-rose-500/50 bg-rose-500/15 px-3 py-1 font-semibold text-rose-300';
  } else if (remaining <= 200) {
    el.quotaText.textContent = `Quota: ${remaining} / ${limit} chars left`;
    el.quotaPill.className =
      'inline-flex items-center gap-1.5 rounded-full border border-amber-500/45 bg-amber-500/15 px-3 py-1 font-medium text-amber-300';
  } else {
    el.quotaText.textContent = `Quota: ${remaining} / ${limit} chars left`;
    el.quotaPill.className =
      'inline-flex items-center gap-1.5 rounded-full border border-emerald-500/35 bg-[#111c1a] px-3 py-1 font-medium text-emerald-300';
  }
}

function ensureEmptyStateHidden() {
  if (el.emptyState) {
    el.emptyState.classList.add('hidden');
  }
}

function attachAudioButton(bubble, audioBase64, audioFormat = 'wav') {
  if (!audioBase64) return;
  const audioRow = document.createElement('div');
  audioRow.className = 'flex items-center gap-2 pt-0.5';
  const playBtn = document.createElement('button');
  playBtn.type = 'button';
  playBtn.className =
    'inline-flex items-center gap-1.5 rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-2.5 py-1 text-xs font-medium text-emerald-300 hover:bg-emerald-500/20 transition';
  playBtn.innerHTML = `
    <svg class="w-3.5 h-3.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" stroke-width="2">
      <path stroke-linecap="round" stroke-linejoin="round" d="M14.752 11.168l-3.197-2.132A1 1 0 0010 9.87v4.263a1 1 0 001.555.832l3.197-2.132a1 1 0 000-1.664z" />
      <path stroke-linecap="round" stroke-linejoin="round" d="M21 12a9 9 0 11-18 0 9 9 0 0118 0z" />
    </svg>
    <span>सुनें (Play Audio)</span>
  `;
  playBtn.addEventListener('click', () => playBase64Wav(audioBase64, audioFormat || 'wav'));
  audioRow.appendChild(playBtn);
  bubble.appendChild(audioRow);
}

function attachPumpActionButtons(bubble, pendingConfirmation, pendingPumpDetails) {
  if (!pendingConfirmation) return;
  const stage = pendingPumpDetails?.stage || 'awaiting_confirm';
  const confirmBox = document.createElement('div');
  confirmBox.className = 'pt-2 border-t border-emerald-900/50 flex flex-wrap items-center gap-2';

  const buttons = [];
  const disableAll = () => {
    buttons.forEach((b) => {
      b.disabled = true;
      b.classList.add('opacity-50', 'cursor-not-allowed');
    });
  };

  if (stage === 'awaiting_duration') {
    [5, 10, 15].forEach((mins) => {
      const durBtn = document.createElement('button');
      durBtn.type = 'button';
      durBtn.className =
        'inline-flex items-center gap-1 rounded-xl bg-emerald-500 hover:bg-emerald-400 px-3 py-1.5 text-xs font-semibold text-[#061410] transition';
      durBtn.textContent = `${mins} मिनट`;
      durBtn.addEventListener('click', () => {
        disableAll();
        sendTextQuery(`${mins} मिनट`);
      });
      buttons.push(durBtn);
      confirmBox.appendChild(durBtn);
    });
    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className =
      'inline-flex items-center gap-1.5 rounded-xl border border-rose-500/40 bg-rose-500/10 hover:bg-rose-500/20 px-3 py-1.5 text-xs font-semibold text-rose-300 transition';
    cancelBtn.textContent = 'रद्द करें (Cancel)';
    cancelBtn.addEventListener('click', () => {
      disableAll();
      sendTextQuery('नहीं');
    });
    buttons.push(cancelBtn);
    confirmBox.appendChild(cancelBtn);
  } else {
    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    const actionLabel =
      pendingPumpDetails?.action === 'OFF' ? 'हाँ, पंप बंद करें (Confirm)' : 'हाँ, पंप चालू करें (Confirm)';
    confirmBtn.className =
      'inline-flex items-center gap-1.5 rounded-xl bg-emerald-500 hover:bg-emerald-400 px-3 py-1.5 text-xs font-semibold text-[#061410] transition';
    confirmBtn.textContent = actionLabel;

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className =
      'inline-flex items-center gap-1.5 rounded-xl border border-rose-500/40 bg-rose-500/10 hover:bg-rose-500/20 px-3 py-1.5 text-xs font-semibold text-rose-300 transition';
    cancelBtn.textContent = 'नहीं (Cancel)';

    confirmBtn.addEventListener('click', () => {
      disableAll();
      sendTextQuery('हाँ');
    });
    cancelBtn.addEventListener('click', () => {
      disableAll();
      sendTextQuery('नहीं');
    });

    buttons.push(confirmBtn, cancelBtn);
    confirmBox.appendChild(confirmBtn);
    confirmBox.appendChild(cancelBtn);
  }

  bubble.appendChild(confirmBox);
}

function createAssistantStreamingBubble(isAlert = false) {
  ensureEmptyStateHidden();
  const wrapper = document.createElement('div');
  wrapper.className = 'flex justify-start';

  const bubble = document.createElement('div');
  bubble.className = isAlert
    ? 'max-w-[88%] sm:max-w-[78%] rounded-2xl rounded-bl-sm bg-rose-600/20 border border-rose-500/60 px-4 py-3 text-sm text-rose-100 shadow-sm space-y-2.5'
    : 'max-w-[88%] sm:max-w-[78%] rounded-2xl rounded-bl-sm bg-[#0a1110] border border-emerald-900/60 px-4 py-3 text-sm text-slate-100 shadow-sm space-y-2.5';

  const textEl = document.createElement('p');
  textEl.className = 'leading-relaxed whitespace-pre-wrap typing-cursor';
  bubble.appendChild(textEl);

  wrapper.appendChild(bubble);
  el.chatMessages.appendChild(wrapper);
  el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
  return { wrapper, bubble, textEl };
}

function appendMessage({
  role,
  text,
  audioBase64 = null,
  audioFormat = 'wav',
  pendingConfirmation = false,
  pendingPumpDetails = null,
  isVoiceTranscript = false,
  detectedLanguage = null,
  isAlert = false,
}) {
  ensureEmptyStateHidden();

  const wrapper = document.createElement('div');
  wrapper.className = role === 'user' ? 'flex justify-end' : 'flex justify-start';

  const bubble = document.createElement('div');
  if (role === 'user') {
    bubble.className =
      'max-w-[85%] sm:max-w-[72%] rounded-2xl rounded-br-sm bg-emerald-600/25 border border-emerald-500/35 px-4 py-2.5 text-sm text-emerald-50 shadow-sm';
  } else if (isAlert) {
    bubble.className =
      'max-w-[88%] sm:max-w-[78%] rounded-2xl rounded-bl-sm bg-rose-600/20 border border-rose-500/60 px-4 py-3 text-sm text-rose-100 shadow-sm space-y-2.5';
  } else {
    bubble.className =
      'max-w-[88%] sm:max-w-[78%] rounded-2xl rounded-bl-sm bg-[#0a1110] border border-emerald-900/60 px-4 py-3 text-sm text-slate-100 shadow-sm space-y-2.5';
  }

  let langPill = null;
  if (role === 'user' && isVoiceTranscript) {
    const tagRow = document.createElement('div');
    tagRow.className = 'flex items-center justify-between gap-2 mb-1';
    const tag = document.createElement('span');
    tag.className = 'text-[11px] text-emerald-300 font-semibold';
    tag.textContent = '🎙️ सुना गया:';
    tagRow.appendChild(tag);

    langPill = document.createElement('span');
    langPill.className = detectedLanguage
      ? 'rounded-md bg-emerald-500/15 border border-emerald-500/30 px-1.5 py-0.5 text-[10px] font-mono text-emerald-200'
      : 'hidden rounded-md bg-emerald-500/15 border border-emerald-500/30 px-1.5 py-0.5 text-[10px] font-mono text-emerald-200';
    langPill.textContent = detectedLanguage || '';
    tagRow.appendChild(langPill);
    bubble.appendChild(tagRow);
  }

  const textEl = document.createElement('p');
  textEl.className = 'leading-relaxed whitespace-pre-wrap';
  textEl.textContent = isVoiceTranscript && text ? `"${text}"` : text;
  bubble.appendChild(textEl);

  if (role === 'assistant') {
    attachAudioButton(bubble, audioBase64, audioFormat);
    attachPumpActionButtons(bubble, pendingConfirmation, pendingPumpDetails);
  }

  wrapper.appendChild(bubble);
  el.chatMessages.appendChild(wrapper);
  el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
  return { wrapper, bubble, textEl, langPill };
}

async function streamTextIntoElement(textEl, fullText) {
  const words = (fullText || '').split(' ');
  textEl.textContent = '';
  for (let i = 0; i < words.length; i += 1) {
    textEl.textContent += (i === 0 ? '' : ' ') + words[i];
    el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  textEl.classList.remove('typing-cursor');
}

function appendLoadingBubble() {
  ensureEmptyStateHidden();
  const wrapper = document.createElement('div');
  wrapper.id = 'loading-bubble';
  wrapper.className = 'flex justify-start';
  wrapper.innerHTML = `
    <div class="rounded-2xl rounded-bl-sm bg-[#0a1110] border border-emerald-900/60 px-4 py-3 text-xs text-emerald-300 flex items-center gap-2">
      <span class="h-2 w-2 rounded-full bg-emerald-400 animate-bounce"></span>
      <span>कृषि मित्र सोच रहा है...</span>
    </div>
  `;
  el.chatMessages.appendChild(wrapper);
  el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
}

function removeLoadingBubble() {
  const node = document.getElementById('loading-bubble');
  if (node) node.remove();
}

function setBusy(busy) {
  state.isBusy = busy;
  el.sendBtn.disabled = busy;
  el.chatInput.disabled = busy;
  el.micBtn.disabled = busy && !state.isRecording;
}

function clearTranscript() {
  state.turnCount = 0;
  el.turnCounter.textContent = '0 turns';
  el.chatMessages.innerHTML = '';
  if (el.emptyState) {
    el.emptyState.classList.remove('hidden');
    el.chatMessages.appendChild(el.emptyState);
  }
}

function incrementTurns() {
  state.turnCount += 1;
  el.turnCounter.textContent = `${state.turnCount} turn${state.turnCount === 1 ? '' : 's'}`;
}

async function refreshAfterTurn(data) {
  if (data && typeof data.used_chars_today === 'number' && typeof data.daily_char_limit === 'number') {
    const remaining = Math.max(0, data.daily_char_limit - data.used_chars_today);
    updateQuotaPill(remaining, data.daily_char_limit, data.quota_exceeded);
  } else {
    await fetchQuota();
  }
  await fetchFarmStatus();
}

async function sendTextQuery(rawQuery) {
  if (state.isRecording) {
    forceStopMicrophoneAndResetBuffers({ discardRecording: true });
  }
  const query = rawQuery.trim();
  if (!query || state.isBusy) return;

  appendMessage({ role: 'user', text: query });
  el.chatInput.value = '';
  clearVoiceBuffers();
  setBusy(true);
  appendLoadingBubble();

  const reqBody = JSON.stringify({
    farmer_id: state.currentFarmerId,
    farm_id: state.currentFarmId,
    zone_id: state.currentZoneId,
    query,
    language_code: getSelectedLanguageHint(),
    include_audio: state.autoPlayAudio,
  });

  try {
    const resp = await fetch('/api/v1/agent/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: reqBody,
    });

    if (!resp.ok || !resp.body) {
      const errText = await resp.text().catch(() => '');
      console.error('Stream endpoint failed, falling back to /api/v1/agent/text:', resp.status, errText);

      const fallbackResp = await fetch('/api/v1/agent/text', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: reqBody,
      });
      if (!fallbackResp.ok) {
        const fbErr = await fallbackResp.text().catch(() => '');
        console.error('Text endpoint failed:', fallbackResp.status, fbErr);
        removeLoadingBubble();
        appendMessage({
          role: 'assistant',
          text: `सर्वर से संपर्क नहीं हो सका (HTTP ${fallbackResp.status}).`,
        });
        return;
      }

      const data = await fallbackResp.json();
      removeLoadingBubble();
      incrementTurns();
      appendMessage({
        role: 'assistant',
        text: data.reply_text || '',
        audioBase64: data.audio_base64,
        audioFormat: data.audio_format || 'wav',
        pendingConfirmation: Boolean(data.pending_confirmation),
        pendingPumpDetails: data.pending_pump_details || null,
      });
      if (state.autoPlayAudio && data.audio_base64) {
        playBase64Wav(data.audio_base64, data.audio_format || 'wav');
      }
      await refreshAfterTurn(data);
      return;
    }

    removeLoadingBubble();
    incrementTurns();
    const { bubble, textEl } = createAssistantStreamingBubble();

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let meta = {};
    let audioPayload = null;

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      const frames = buffer.split('\n\n');
      buffer = frames.pop() || '';

      for (const frame of frames) {
        let evName = 'message';
        let dataLine = '';
        for (const line of frame.split('\n')) {
          if (line.startsWith('event:')) evName = line.slice(6).trim();
          else if (line.startsWith('data:')) dataLine += line.slice(5).trim();
        }
        if (!dataLine) continue;
        const parsed = JSON.parse(dataLine);
        if (evName === 'meta') {
          meta = parsed;
        } else if (evName === 'token') {
          textEl.textContent += parsed.token || '';
          el.chatMessages.scrollTop = el.chatMessages.scrollHeight;
        } else if (evName === 'audio') {
          audioPayload = parsed;
        }
      }
    }

    textEl.classList.remove('typing-cursor');
    if (audioPayload?.audio_base64) {
      attachAudioButton(bubble, audioPayload.audio_base64, audioPayload.audio_format || 'wav');
      if (state.autoPlayAudio) {
        playBase64Wav(audioPayload.audio_base64, audioPayload.audio_format || 'wav');
      }
    }
    attachPumpActionButtons(
      bubble,
      Boolean(meta.pending_confirmation),
      meta.pending_pump_details || null
    );
    await refreshAfterTurn(meta);
  } catch (err) {
    console.error('sendTextQuery error:', err);
    removeLoadingBubble();
    appendMessage({ role: 'assistant', text: 'नेटवर्क त्रुटि: कृपया पुनः प्रयास करें।' });
  } finally {
    setBusy(false);
    el.chatInput.focus();
  }
}

async function sendVoiceBlob(blob, mimeType, liveInterimFallback = '') {
  const userMsgRef = appendMessage({
    role: 'user',
    text: liveInterimFallback || 'आवाज़ भेजी जा रही है...',
    isVoiceTranscript: true,
    detectedLanguage: null,
  });

  setBusy(true);
  appendLoadingBubble();

  try {
    const ext = mimeType.includes('wav')
      ? 'wav'
      : mimeType.includes('ogg')
      ? 'ogg'
      : mimeType.includes('mp4')
      ? 'm4a'
      : 'webm';
    const formData = new FormData();
    formData.append('farmer_id', state.currentFarmerId);
    formData.append('farm_id', state.currentFarmId);
    if (state.currentZoneId) {
      formData.append('zone_id', state.currentZoneId);
    }
    formData.append('language_code', getSelectedLanguageHint() || 'hi-IN');
    if (liveInterimFallback) {
      formData.append('browser_transcript', liveInterimFallback);
    }
    formData.append('audio', blob, `farmer_voice.${ext}`);

    const resp = await fetch('/api/v1/agent/voice', {
      method: 'POST',
      body: formData,
    });
    const data = await resp.json();
    removeLoadingBubble();

    if (!resp.ok) {
      appendMessage({
        role: 'assistant',
        text: data.detail || 'आवाज़ समझने में समस्या आई। कृपया पुनः बोलें।',
      });
      return;
    }

    const shownTranscript = (data.transcript || liveInterimFallback || '').trim();
    if (userMsgRef?.textEl) {
      userMsgRef.textEl.textContent = shownTranscript ? `"${shownTranscript}"` : '🎤 (Voice Query)';
    }
    if (userMsgRef?.langPill && data.language_code) {
      userMsgRef.langPill.textContent = data.language_code;
      userMsgRef.langPill.classList.remove('hidden');
    }

    incrementTurns();
    const { bubble, textEl } = createAssistantStreamingBubble();
    await streamTextIntoElement(textEl, data.reply_text || '');
    attachAudioButton(bubble, data.audio_base64, data.audio_format || 'wav');
    attachPumpActionButtons(
      bubble,
      Boolean(data.pending_confirmation),
      data.pending_pump_details || null
    );

    if (state.autoPlayAudio && data.audio_base64) {
      playBase64Wav(data.audio_base64, data.audio_format || 'wav');
    }

    await refreshAfterTurn(data);
  } catch (err) {
    removeLoadingBubble();
    appendMessage({ role: 'assistant', text: 'आवाज़ भेजने में नेटवर्क त्रुटि हुई।' });
  } finally {
    setBusy(false);
  }
}

async function simulateLoadSensor(tankWeightKg) {
  if (!state.currentZoneId || state.isBusy) return;
  try {
    const resp = await fetch('/api/v1/telemetry/load-sensor', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        farm_id: state.currentFarmId,
        zone_id: state.currentZoneId,
        tank_weight_kg: tankWeightKg,
        language_code: getSelectedLanguageHint() || 'hi-IN',
      }),
    });
    if (!resp.ok) return;
    const data = await resp.json();

    if (data.tank_empty && data.alert_text) {
      el.tankEmergencyText.textContent = data.alert_text;
      el.tankEmergencyBanner.classList.remove('hidden');
      incrementTurns();
      appendMessage({
        role: 'assistant',
        text: data.alert_text,
        audioBase64: data.audio_base64,
        audioFormat: data.audio_format || 'wav',
        isAlert: true,
      });
      if (state.autoPlayAudio && data.audio_base64) {
        playBase64Wav(data.audio_base64, data.audio_format || 'wav');
      }
    } else {
      el.tankEmergencyBanner.classList.add('hidden');
    }
    await fetchFarmStatus();
  } catch (err) {
    console.warn('Load sensor update failed:', err);
  }
}

function clearVoiceBuffers() {
  state.finalTranscript = '';
  state.interimTranscript = '';
  state.liveTranscript = '';
  if (el.liveTranscriptText) {
    el.liveTranscriptText.textContent = '';
  }
  if (el.chatInput) {
    el.chatInput.value = '';
  }
  if (el.voicePreviewBox) {
    el.voicePreviewBox.classList.add('hidden');
  }
}

function stopLiveSpeechRecognition() {
  if (state.speechRecognition) {
    try {
      state.speechRecognition.onresult = null;
      state.speechRecognition.onerror = null;
      state.speechRecognition.onend = null;
      state.speechRecognition.abort();
    } catch (err) {
      try {
        state.speechRecognition.stop();
      } catch (_) {
        // Ignore already stopped
      }
    }
    state.speechRecognition = null;
  }
}

function stopMediaStreamTracks() {
  if (state.mediaStream) {
    try {
      state.mediaStream.getTracks().forEach((t) => {
        try {
          t.stop();
        } catch (_) {
          // Ignore track stop errors
        }
      });
    } catch (_) {
      // Ignore
    }
    state.mediaStream = null;
  }
}

function forceStopMicrophoneAndResetBuffers({ discardRecording = false } = {}) {
  stopLiveSpeechRecognition();
  if (state.mediaRecorder) {
    const rec = state.mediaRecorder;
    if (discardRecording) {
      rec.ondataavailable = null;
      rec.onstop = null;
    }
    try {
      if (rec.state !== 'inactive') {
        rec.stop();
      }
    } catch (_) {
      // Ignore
    }
    if (discardRecording) {
      state.mediaRecorder = null;
      state.audioChunks = [];
    }
  }
  if (discardRecording) {
    stopMediaStreamTracks();
  }
  state.isRecording = false;
  el.micBtn.classList.remove('mic-recording');
  if (discardRecording) {
    clearVoiceBuffers();
  } else {
    el.voicePreviewBox.classList.add('hidden');
    el.liveTranscriptText.textContent = '';
    el.chatInput.value = '';
  }
}

function startLiveSpeechRecognition() {
  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  state.finalTranscript = '';
  state.interimTranscript = '';
  state.liveTranscript = '';
  if (!SpeechRecognition) {
    el.liveTranscriptText.textContent = 'ऑडियो रिकॉर्ड हो रहा है... (लाइव ट्रांसक्रिप्ट समर्थित नहीं)';
    return;
  }

  try {
    const recognition = new SpeechRecognition();
    recognition.lang = getSelectedLanguageHint() || 'hi-IN';
    recognition.interimResults = true;
    recognition.continuous = true;

    recognition.onresult = (event) => {
      if (!state.isRecording) return;
      let finalChunk = '';
      let interimChunk = '';
      for (let i = 0; i < event.results.length; i += 1) {
        const piece = event.results[i][0]?.transcript || '';
        if (event.results[i].isFinal) {
          finalChunk += piece + ' ';
        } else {
          interimChunk += piece;
        }
      }
      state.finalTranscript = finalChunk.trim();
      state.interimTranscript = interimChunk.trim();
      const combined = `${state.finalTranscript} ${state.interimTranscript}`.trim();
      state.liveTranscript = combined;
      if (combined) {
        el.liveTranscriptText.textContent = `"${combined}"`;
        el.chatInput.value = combined;
      }
    };

    recognition.onerror = () => {
      // Fallback silently; MediaRecorder continues capturing audio
    };

    recognition.start();
    state.speechRecognition = recognition;
  } catch (err) {
    state.speechRecognition = null;
  }
}

async function startRecording() {
  if (state.isBusy || state.isRecording) return;
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    appendMessage({
      role: 'assistant',
      text: 'आपके ब्राउज़र में माइक्रोफ़ोन रिकॉर्डिंग उपलब्ध नहीं है। कृपया टाइप करके पूछें।',
    });
    return;
  }

  // Force-reset all transcript buffers before starting a new voice session
  clearVoiceBuffers();

  try {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const preferredTypes = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg', 'audio/mp4'];
    const supportedType = preferredTypes.find((t) => MediaRecorder.isTypeSupported(t)) || '';
    const recorder = supportedType
      ? new MediaRecorder(stream, { mimeType: supportedType })
      : new MediaRecorder(stream);

    state.audioChunks = [];
    state.mediaStream = stream;
    state.mediaRecorder = recorder;
    state.isRecording = true;

    el.liveTranscriptText.textContent = 'बोलिए, आपकी आवाज़ यहाँ लाइव दिखेगी...';
    el.micBtn.classList.add('mic-recording');
    el.voicePreviewBox.classList.remove('hidden');
    startLiveSpeechRecognition();

    recorder.ondataavailable = (event) => {
      if (event.data && event.data.size > 0) {
        state.audioChunks.push(event.data);
      }
    };

    recorder.onstop = () => {
      stopLiveSpeechRecognition();
      stopMediaStreamTracks();
      const finalMime = recorder.mimeType || 'audio/webm';
      const audioBlob = new Blob(state.audioChunks, { type: finalMime });
      const liveSnapshot = state.liveTranscript.trim();
      state.mediaRecorder = null;
      state.audioChunks = [];
      clearVoiceBuffers();
      if (audioBlob.size > 0) {
        sendVoiceBlob(audioBlob, finalMime, liveSnapshot);
      }
    };

    recorder.start();
  } catch (err) {
    forceStopMicrophoneAndResetBuffers({ discardRecording: true });
    appendMessage({
      role: 'assistant',
      text: 'माइक्रोफ़ोन की अनुमति नहीं मिली। कृपया ब्राउज़र अनुमति दें या लिखकर पूछें।',
    });
  }
}

async function toggleRecording() {
  if (state.isRecording) {
    forceStopMicrophoneAndResetBuffers({ discardRecording: false });
    return;
  }
  await startRecording();
}

// --- Event Listeners ---

el.farmSelect.addEventListener('change', async () => {
  state.currentFarmId = el.farmSelect.value;
  state.currentZoneId = null;
  clearTranscript();
  await fetchFarmStatus();
  await fetchQuota();
});

el.zoneSelect.addEventListener('change', () => {
  state.currentZoneId = el.zoneSelect.value;
  renderZoneCards();
});

el.audioToggleBtn.addEventListener('click', () => {
  state.autoPlayAudio = !state.autoPlayAudio;
  el.audioToggleLabel.textContent = state.autoPlayAudio ? 'आवाज़ चालू' : 'आवाज़ बंद';
  el.audioToggleBtn.className = state.autoPlayAudio
    ? 'inline-flex items-center gap-1.5 rounded-xl border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 text-xs sm:text-sm font-medium text-emerald-300 hover:bg-emerald-500/25 transition'
    : 'inline-flex items-center gap-1.5 rounded-xl border border-slate-700 bg-[#0a1110] px-3 py-1.5 text-xs sm:text-sm font-medium text-slate-400 hover:text-white transition';
});

el.clearChatBtn.addEventListener('click', clearTranscript);

el.suggestionChips.addEventListener('click', (event) => {
  const btn = event.target.closest('.suggestion-chip');
  if (!btn) return;
  const query = btn.getAttribute('data-query');
  if (query) {
    sendTextQuery(query);
  }
});

el.chatForm.addEventListener('submit', (event) => {
  event.preventDefault();
  sendTextQuery(el.chatInput.value);
});

el.micBtn.addEventListener('click', toggleRecording);

el.simulateEmptyTankBtn.addEventListener('click', () => simulateLoadSensor(1.0));
el.resetTankBtn.addEventListener('click', () => simulateLoadSensor(18.5));

// --- Initialization ---

async function init() {
  try {
    await fetchFarms();
    await fetchFarmStatus();
    await fetchQuota();
  } catch (err) {
    el.telemetryStatusText.textContent = 'Soil Telemetry: Offline';
    console.error('Initialization failed:', err);
  }
}

init();
