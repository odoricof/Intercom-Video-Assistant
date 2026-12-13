/* Card "sip-webrtc-card": parla, ascolta e guarda una chiamata SIP dal browser.
 *
 * type: custom:sip-webrtc-card
 * entry_id: <id della voce SIP>          (obbligatorio)
 * media_player: media_player.xxx         (obbligatorio, linea SIP)
 * number: "100"                          (se manca non compone: usa una chiamata gia' attiva)
 * name: Videocitofono                    (facoltativo)
 * video: true                            (facoltativo, mostra il video della chiamata SIP; false per solo audio)
 * fps: 5                                (facoltativo, immagini al secondo del video: da 1 a 25, di solito 5-15)
 * video_mode: auto                      (facoltativo: auto = H.264 se il browser lo decodifica, altrimenti immagini; h264 o jpeg per forzare)
 * ring: true                             (facoltativo, suoneria nel browser sulle chiamate in arrivo; false per disattivarla)
 * popup: true                            (facoltativo, a chiamata in arrivo apre da sola la pagina con questa card; false per disattivarlo)
 * preview: true                          (facoltativo, mostra il video mentre squilla, prima di rispondere; false per disattivarlo)
 *                                         (l'apriporta e il suo metodo si impostano nelle opzioni dell'integrazione)
 *
 * Pulsanti (tutti uguali, larghi come la card, con l'icona al centro):
 *   in attesa        -> Apriporta (chiave) e Guarda (occhio, chiama il videocitofono)
 *   chiamata arrivo  -> Apriporta, Rispondi (cornetta sollevata) e Rifiuta (cornetta abbassata)
 *   in conversazione -> Apriporta e Termina (cornetta abbassata)
 * L'apriporta durante la conversazione manda il codice; senza conversazione la card risponde
 * (o chiama il videocitofono), manda il codice e riaggancia da sola.
 *
 * Audio e video viaggiano dentro il WebSocket di Home Assistant (niente WebRTC):
 * funzionano quindi anche da fuori casa, attraverso il tunnel.
 * Il microfono funziona solo se Home Assistant e' aperto in HTTPS.
 * Il video H.264 e' inoltrato cosi' com'e' e decodificato dal browser (fluido, leggero); se il browser
 * non lo sa fare la card passa da sola alle immagini JPEG (fps). Si vede a chiamata in corso e,
 * se il videocitofono lo manda, anche mentre squilla (anteprima, senza audio).
 */
const MIC_BLOCK_SECONDS = 0.04;
const POPUP_KEY = "sip-webrtc-card-page";
// Icone Material Design (24x24). La cornetta sollevata e' quella di "phone" ruotata
// per stare inclinata come sui videocitofoni (bassa a sinistra, alta a destra).
const MDI_PHONE =
  "M6.62,10.79C8.06,13.62 10.38,15.94 13.21,17.38L15.41,15.18C15.69,14.9 16.08,14.82 16.43,14.93C17.55,15.3 18.75,15.5 20,15.5A1,1 0 0,1 21,16.5V20A1,1 0 0,1 20,21A17,17 0 0,1 3,4A1,1 0 0,1 4,3H7.5A1,1 0 0,1 8.5,4C8.5,5.25 8.7,6.45 9.07,7.57C9.18,7.92 9.1,8.31 8.82,8.59L6.62,10.79Z";
const ICONS = {
  key: '<path d="M7,14A2,2 0 0,1 5,12A2,2 0 0,1 7,10A2,2 0 0,1 9,12A2,2 0 0,1 7,14M12.65,10C11.83,7.67 9.61,6 7,6A6,6 0 0,0 1,12A6,6 0 0,0 7,18C9.61,18 11.83,16.33 12.65,14H17V18H21V14H23V10H12.65Z"/>',
  eye: '<path d="M12,9A3,3 0 0,0 9,12A3,3 0 0,0 12,15A3,3 0 0,0 15,12A3,3 0 0,0 12,9M12,17A5,5 0 0,1 7,12A5,5 0 0,1 12,7A5,5 0 0,1 17,12A5,5 0 0,1 12,17M12,4.5C7,4.5 2.73,7.61 1,12C2.73,16.39 7,19.5 12,19.5C17,19.5 21.27,16.39 23,12C21.27,7.61 17,4.5 12,4.5Z"/>',
  answer: `<path transform="rotate(100 12 12)" d="${MDI_PHONE}"/>`,
  hangup: '<path d="M12,9C10.4,9 8.85,9.25 7.4,9.72V12.82C7.4,13.22 7.17,13.56 6.84,13.72C5.86,14.21 4.97,14.84 4.17,15.57C4,15.75 3.75,15.86 3.5,15.86C3.2,15.86 2.95,15.74 2.77,15.56L0.29,13.08C0.11,12.9 0,12.65 0,12.38C0,12.1 0.11,11.85 0.29,11.67C3.34,8.77 7.46,7 12,7C16.54,7 20.66,8.77 23.71,11.67C23.89,11.85 24,12.1 24,12.38C24,12.65 23.89,12.9 23.71,13.08L21.23,15.56C21.05,15.74 20.8,15.86 20.5,15.86C20.25,15.86 20,15.75 19.82,15.57C19.03,14.84 18.14,14.21 17.16,13.72C16.83,13.56 16.6,13.22 16.6,12.82V9.72C15.15,9.25 13.6,9 12,9Z"/>',
};

// Apertura automatica: il file della card viene caricato da Home Assistant su ogni pagina,
// quindi qui si controlla ogni secondo se c'e' una chiamata in arrivo e, se l'app e' in
// primo piano, si passa alla pagina dove sta la card (Rispondi/Rifiuta).
function sipIsDesktop() {
  return !/Android|iPhone|iPad|Mobile/i.test(navigator.userAgent || "");
}

function sipDesktopNotify(caller) {
  // Avviso del sistema operativo sul PC; serve il permesso dato dal pulsante della card.
  if (typeof Notification !== "function" || Notification.permission !== "granted") return;
  try {
    const n = new Notification("Videocitofono", {
      body: caller ? `Chiamata in arrivo da ${caller}` : "Chiamata in arrivo",
      tag: "sip-incoming-call",
      requireInteraction: true,
    });
    n.onclick = () => {
      window.focus();
      n.close();
    };
    setTimeout(() => n.close(), 45000);
  } catch (err) {
    /* browser che non permette l'avviso: resta la sola apertura della pagina */
  }
}

function sipPopupWatcher() {
  if (window.__sipWebrtcWatcher) return;
  window.__sipWebrtcWatcher = true;
  let handled = false;
  setInterval(() => {
    try {
      const ha = document.querySelector("home-assistant");
      const states = ha && ha.hass && ha.hass.states;
      if (!states) return;
      const lineId = Object.keys(states).find(
        (id) =>
          id.startsWith("media_player.") &&
          states[id].state === "on" &&
          states[id].attributes.media_title === "Incoming call"
      );
      if (!lineId) {
        handled = false;
      } else if (!handled) {
        handled = true;
        const path = localStorage.getItem(POPUP_KEY);
        if (path && window.location.pathname !== path) {
          window.history.pushState(null, "", path);
          window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
        }
        // Scheda del browser in secondo piano (tipicamente sul PC): avviso del sistema.
        if (path && document.visibilityState !== "visible") {
          sipDesktopNotify(states[lineId].attributes.media_artist || "");
        }
      }
    } catch (err) {
      /* si riprova al prossimo secondo */
    }
  }, 1000);
}
sipPopupWatcher();
const MIC_WORKLET = `
class SipMic extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch) this.port.postMessage(ch.slice(0));
    return true;
  }
}
registerProcessor("sip-mic", SipMic);
`;

class SipWebrtcCard extends HTMLElement {
  setConfig(config) {
    if (!config.entry_id || !config.media_player) {
      throw new Error("entry_id e media_player sono obbligatori");
    }
    this._config = config;
    this._state = "idle";
    this._rememberPage();
    this._render();
  }

  _canAskNotify() {
    return (
      this._config.popup !== false &&
      sipIsDesktop() &&
      typeof Notification === "function" &&
      Notification.permission === "default"
    );
  }

  _rememberPage() {
    // Ricorda la pagina dove sta la card: a chiamata in arrivo ci si va da soli.
    try {
      if (this._config.popup === false) localStorage.removeItem(POPUP_KEY);
      else localStorage.setItem(POPUP_KEY, window.location.pathname);
    } catch (err) {
      /* senza memoria locale niente apertura automatica */
    }
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._config) return;
    const st = hass.states[this._config.media_player];
    const incoming = !!st && st.state === "on" && st.attributes.media_title === "Incoming call";
    const caller = incoming ? st.attributes.media_artist || "" : "";
    if (incoming !== this._incoming || caller !== this._caller) {
      this._incoming = incoming;
      this._caller = caller;
      if (this._state === "idle") this._render();
    }
    this._syncPreview();
  }

  // -- anteprima: video mentre squilla, prima di rispondere -----------------
  _previewWanted() {
    const c = this._config;
    return !!this._incoming && this._state === "idle" && c.video !== false && c.preview !== false;
  }

  _syncPreview() {
    // Un solo tentativo per ogni chiamata in arrivo.
    if (!this._incoming) this._previewTried = false;
    if (this._previewWanted()) {
      if (!this._previewUnsub && !this._previewStarting && !this._previewTried) this._startPreview();
    } else if (this._state === "idle" && (this._previewUnsub || this._previewStarting || this._inPreview)) {
      // Ha smesso di squillare (rifiutata, risposta altrove o chiusa): via l'anteprima.
      this._stopPreview(true);
    }
  }

  _resetVideoState() {
    this._vmode = "";
    this._h264Ok = false;
    this._needKey = true;
    // Con il decodificatore ancora aperto i tempi continuano a crescere.
    if (!this._decoder) this._ts = 0;
  }

  async _startPreview() {
    const c = this._config;
    this._previewTried = true;
    this._previewStarting = true;
    const token = (this._previewToken = (this._previewToken || 0) + 1);
    this._resetVideoState();
    this._inPreview = true;
    try {
      const unsub = await this._hass.connection.subscribeMessage((ev) => this._onPreviewEvent(ev), {
        type: "sip/stream",
        entry_id: c.entry_id,
        video: true,
        fps: Math.min(25, Math.max(1, Number(c.fps) || 5)),
        video_mode: this._wantedMode(),
        wait_for_call: 8,
        preview: true,
      });
      if (token !== this._previewToken) {
        // Nel frattempo l'anteprima non serve piu'.
        try {
          unsub();
        } catch (err) {
          /* gia' chiusa */
        }
        return;
      }
      this._previewUnsub = unsub;
    } catch (err) {
      // Nessuna anteprima (il videocitofono non la manda): resta la sola suoneria.
      if (token === this._previewToken) this._inPreview = false;
    } finally {
      if (token === this._previewToken) this._previewStarting = false;
    }
  }

  _stopPreview(hide) {
    this._previewToken = (this._previewToken || 0) + 1;
    this._previewStarting = false;
    this._inPreview = false;
    if (this._previewUnsub) {
      try {
        this._previewUnsub();
      } catch (err) {
        /* gia' chiusa */
      }
      this._previewUnsub = null;
    }
    if (hide) this._hideVideo();
  }

  _onPreviewEvent(ev) {
    if (!this._inPreview) return;
    if (ev.s) {
      this._vmode = ev.s.vm || "jpeg";
    } else if (ev.h) {
      this._onH264(ev);
    } else if (ev.v) {
      this._showFrame(ev.v);
    } else if (ev.e) {
      // Fine anteprima dal server: se si sta rispondendo il video resta finche' arriva quello della chiamata.
      this._previewUnsub = null;
      this._stopPreview(this._state === "idle");
    }
  }

  getCardSize() {
    return this._config && this._config.video === false ? 3 : 6;
  }

  _esc(text) {
    return String(text).replace(/[&<>"']/g, (ch) => (
      { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
  }

  _ensureSkeleton() {
    if (this._root) return;
    this._root = this.attachShadow({ mode: "open" });
    this._root.innerHTML = `
      <style>
        .body { padding: 16px; }
        #video:empty { display: none; }
        #video { overflow: hidden; background: #000; }
        #video canvas { display: block; width: 100%; max-height: 70vh; object-fit: contain; background: #000; }
        #video img { display: block; width: 100%; max-height: 70vh; object-fit: contain; background: #000; }
        .buttons { display: flex; flex-direction: column; gap: 10px; }
        .btn { display: flex; align-items: center; justify-content: center; width: 100%;
               height: 56px; padding: 0; border: 0; border-radius: 12px; cursor: pointer;
               color: #fff; -webkit-tap-highlight-color: transparent; }
        .btn svg { width: 32px; height: 32px; fill: currentColor; }
        .btn:active { filter: brightness(0.9); }
        .btn:disabled { opacity: .5; cursor: default; }
        /* azzurro spento di Home Assistant */
        .door { background: #5f87a6;
                background: color-mix(in srgb, var(--primary-color, #03a9f4) 35%, #6c7a89); }
        .green { background: var(--success-color, #43a047); }
        .red { background: var(--error-color, #db4437); }
        .msg { margin-top: 10px; color: var(--secondary-text-color); min-height: 1.2em; text-align: center; }
        .link { display: block; margin: 8px auto 0; padding: 4px 8px; border: 0; background: none;
                color: var(--primary-color); cursor: pointer; font-size: .9rem; }
      </style>
      <ha-card>
        <div id="video"></div>
        <div class="body">
          <div class="buttons" id="controls"></div>
          <div class="msg" id="msg"></div>
          <div id="extra"></div>
        </div>
      </ha-card>`;
  }

  _button(id, cls, icon, label, disabled) {
    return `<button class="btn ${cls}" id="${id}" title="${label}" aria-label="${label}" ${
      disabled ? "disabled" : ""
    }><svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[icon]}</svg></button>`;
  }

  _render(message) {
    this._ensureSkeleton();
    const c = this._config;
    const busy = this._state === "connecting";
    const live = this._state === "live";
    const ringing = this._state === "idle" && !!this._incoming;
    this._root.querySelector("ha-card").setAttribute("header", c.name || "Videocitofono");
    // Apriporta sempre in alto; sotto i pulsanti della chiamata.
    let buttons = this._button("door", "door", "key", "Apri porta", this._doorBusy);
    if (live || busy) {
      buttons += this._button("stop", "red", "hangup", "Termina");
    } else if (ringing) {
      buttons += this._button("answer", "green", "answer", "Rispondi", this._doorBusy);
      buttons += this._button("decline", "red", "hangup", "Rifiuta", this._doorBusy);
    } else {
      buttons += this._button("start", "green", "eye", "Guarda", this._doorBusy || !c.number);
    }
    let text = message;
    if (!text) {
      if (this._doorBusy) text = "Apertura porta...";
      else if (live) text = "In linea";
      else if (busy) text = "Connessione...";
      else if (ringing) text = `Chiamata in arrivo${this._caller ? " da " + this._caller : ""}`;
      else text = "";
    }
    this._root.getElementById("controls").innerHTML = buttons;
    this._root.getElementById("msg").textContent = text;
    const extra = this._root.getElementById("extra");
    extra.innerHTML =
      !live && !busy && this._canAskNotify()
        ? `<button class="link" id="notif">Attiva avvisi sul PC</button>`
        : "";
    const start = this._root.getElementById("start");
    const answer = this._root.getElementById("answer");
    const decline = this._root.getElementById("decline");
    const stop = this._root.getElementById("stop");
    const door = this._root.getElementById("door");
    const notif = this._root.getElementById("notif");
    if (notif) {
      notif.onclick = () => {
        Notification.requestPermission().then(() => this._render());
      };
    }
    if (door) door.onclick = () => this._openDoor();
    if (start) start.onclick = () => this._connect(false);
    if (answer) answer.onclick = () => this._connect(true);
    if (decline) decline.onclick = () => this._decline();
    if (stop) stop.onclick = () => this._stop();
    this._updateRing();
  }

  // -- apriporta --------------------------------------------------------------
  async _openDoor() {
    const c = this._config;
    if (this._doorBusy) return;
    // Tutta la logica (comando OPEN_DOOR, eventuale ripiego su chiamata+DTMF)
    // sta nell'integrazione: la card chiama l'azione e aspetta l'esito reale.
    this._doorBusy = true;
    this._render();
    let message = "Porta aperta";
    try {
      await this._hass.callService("sip", "open_door", {}, { entity_id: c.media_player });
    } catch (err) {
      message = `Errore apriporta: ${(err && (err.message || err.error)) || err}`;
    }
    this._doorBusy = false;
    // Durante una chiamata lo stato "In linea" resta; a riposo mostra l'esito.
    this._render(this._state === "live" ? undefined : message);
  }

  _showFrame(b64) {
    if (this._state === "idle" && !this._inPreview) return;
    // L'immagine sta fuori dalla grafica che si ridisegna e compare solo quando
    // arriva il primo fotogramma (finche' non arriva, il riquadro resta nascosto).
    if (!this._videoEl) {
      this._videoEl = document.createElement("img");
      this._videoEl.alt = "";
    }
    this._videoEl.src = `data:image/jpeg;base64,${b64}`;
    const box = this._root && this._root.getElementById("video");
    if (box && !box.contains(this._videoEl)) box.replaceChildren(this._videoEl);
  }

  _b64(text) {
    const bin = atob(text);
    const out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  _wantedMode() {
    const m = this._config.video_mode;
    if (m === "jpeg") return "jpeg";
    const ok = typeof window.VideoDecoder === "function" && typeof window.EncodedVideoChunk === "function";
    return ok ? "h264" : "jpeg";
  }

  _askServer(extra) {
    try {
      const preview = this._inPreview && this._state !== "live";
      this._hass.connection.sendMessage({
        type: "sip/stream_video",
        entry_id: this._config.entry_id,
        ...(preview ? { preview: true } : {}),
        ...extra,
      });
    } catch (err) {
      /* collegamento caduto: lo gestisce la chiusura della chiamata */
    }
  }

  _fallbackJpeg() {
    // Il browser non sa decodificare questo video: si passa alle immagini JPEG.
    if (this._vmode !== "h264" || (this._state === "idle" && !this._inPreview)) return;
    this._closeDecoder();
    this._vmode = "jpeg";
    this._askServer({ mode: "jpeg", keyframe: true });
  }

  _closeDecoder() {
    const dec = this._decoder;
    this._decoder = null;
    this._decKey = null;
    if (dec && dec.state !== "closed") {
      try {
        dec.close();
      } catch (err) {
        /* gia' chiuso */
      }
    }
  }

  _onH264(ev) {
    if (this._vmode !== "h264") return;
    if (ev.c && this._decKey !== ev.d) {
      this._closeDecoder();
      try {
        const dec = new VideoDecoder({
          output: (frame) => this._draw(frame),
          error: () => {
            if (this._decoder !== dec) return;
            if (!this._h264Ok) {
              this._fallbackJpeg();
            } else {
              // errore in mezzo al flusso: si riparte dal prossimo fotogramma completo
              this._closeDecoder();
              this._needKey = true;
              this._askServer({ keyframe: true });
            }
          },
        });
        dec.configure({
          codec: ev.c,
          description: this._b64(ev.d),
          optimizeForLatency: true,
        });
        this._decoder = dec;
        this._decKey = ev.d;
        this._needKey = true;
      } catch (err) {
        this._fallbackJpeg();
        return;
      }
    }
    const dec = this._decoder;
    if (!dec || dec.state !== "configured") return;
    if (this._needKey && !ev.k) return; // si parte sempre da un fotogramma completo
    if (dec.decodeQueueSize > 10) {
      // il browser non regge: si salta fino al prossimo fotogramma completo
      this._needKey = true;
      this._askServer({ keyframe: true });
      return;
    }
    if (ev.k) this._needKey = false;
    try {
      dec.decode(
        new EncodedVideoChunk({
          type: ev.k ? "key" : "delta",
          timestamp: this._ts,
          data: this._b64(ev.h),
        })
      );
      this._ts += 40000;
    } catch (err) {
      this._needKey = true;
      this._askServer({ keyframe: true });
    }
  }

  _draw(frame) {
    try {
      if (this._state === "idle" && !this._inPreview) return;
      const box = this._root && this._root.getElementById("video");
      if (!box) return;
      if (!this._canvas) this._canvas = document.createElement("canvas");
      const cv = this._canvas;
      const w = frame.displayWidth || frame.codedWidth;
      const h = frame.displayHeight || frame.codedHeight;
      if (cv.width !== w || cv.height !== h) {
        cv.width = w;
        cv.height = h;
      }
      cv.getContext("2d").drawImage(frame, 0, 0);
      this._h264Ok = true;
      if (!box.contains(cv)) box.replaceChildren(cv);
    } finally {
      frame.close();
    }
  }

  _hideVideo() {
    this._closeDecoder();
    this._canvas = null;
    this._h264Ok = false;
    this._needKey = true;
    this._ts = 0;
    this._vmode = "";
    if (this._videoEl) {
      this._videoEl.removeAttribute("src");
      this._videoEl = null;
    }
    const box = this._root && this._root.getElementById("video");
    if (box) box.replaceChildren();
  }

  _updateRing() {
    const want = !!this._incoming && this._state === "idle" && this._config.ring !== false;
    if (want && !this._ringTimer) {
      this._beep();
      this._ringTimer = setInterval(() => this._beep(), 3000);
    } else if (!want && this._ringTimer) {
      clearInterval(this._ringTimer);
      this._ringTimer = null;
    }
  }

  _audioContext() {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    if (!this._ctx) this._ctx = new Ctx();
    if (this._ctx.state === "suspended") this._ctx.resume();
    return this._ctx;
  }

  _beep() {
    // Suoneria semplice: due squilli. Il browser puo' bloccarla se la pagina non e' mai stata toccata.
    try {
      const ctx = this._audioContext();
      if (!ctx) return;
      [0, 0.6].forEach((offset) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        const t = ctx.currentTime + offset;
        osc.frequency.value = 425;
        gain.gain.setValueAtTime(0.15, t);
        gain.gain.setValueAtTime(0, t + 0.4);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(t);
        osc.stop(t + 0.4);
      });
    } catch (err) {
      /* senza suoneria si va avanti lo stesso */
    }
  }

  _withTimeout(promise, ms, message) {
    let timer;
    const limit = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(message)), ms);
    });
    return Promise.race([promise, limit]).finally(() => clearTimeout(timer));
  }

  async _connect(answering) {
    const c = this._config;
    let called = false;
    this._state = "connecting";
    this._render("Richiesta del microfono...");
    try {
      // L'audio va attivato subito, dentro il gesto dell'utente, altrimenti il browser lo blocca.
      const ctx = this._audioContext();
      const media = navigator.mediaDevices;
      if (!ctx) throw new Error("audio non supportato da questo browser");
      if (!media || !media.getUserMedia) {
        throw new Error(
          window.isSecureContext
            ? "microfono non disponibile su questo dispositivo"
            : "microfono bloccato perche' la pagina non e' HTTPS. Apri Home Assistant con un indirizzo https://"
        );
      }
      this._stream = await this._withTimeout(
        media.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } }),
        20000,
        "permesso del microfono non ricevuto. Controlla i permessi dell'app nelle impostazioni del telefono"
      );
      this._render("Chiamata in corso...");
      if (answering) {
        await this._hass.callService("sip", "answer", {}, { entity_id: c.media_player });
        called = true;
      } else if (c.number) {
        await this._hass.callService(
          "sip", "dial", { number: String(c.number) }, { entity_id: c.media_player }
        );
        called = true;
      }
      this._rate = 0;
      // Con l'anteprima attiva il video continua: lo stato del decodificatore resta com'e'.
      if (!this._inPreview) this._resetVideoState();
      this._nextPlay = 0;
      this._micChunks = [];
      this._micLength = 0;
      this._render("Collegamento audio...");
      // Audio e video della chiamata arrivano come messaggi dentro il WebSocket di Home Assistant.
      this._unsub = await this._withTimeout(
        this._hass.connection.subscribeMessage((ev) => this._onEvent(ev), {
          type: "sip/stream",
          entry_id: c.entry_id,
          video: c.video !== false,
          fps: Math.min(25, Math.max(1, Number(c.fps) || 5)),
          video_mode: this._wantedMode(),
          wait_for_call: 30,
        }),
        40000,
        "nessuna risposta da Home Assistant"
      );
    } catch (err) {
      if (called) {
        try {
          await this._hass.callService("sip", "hangup", {}, { entity_id: c.media_player });
        } catch (e) {
          /* ignora */
        }
      }
      this._cleanup(`Errore: ${err.message || err.code || err}`);
    }
  }

  _onEvent(ev) {
    if (this._state === "idle") return;
    if (ev.s) {
      this._rate = Number(ev.s.rate) || 8000;
      const mode = ev.s.vm || "jpeg";
      if (this._inPreview) {
        // Arriva il video della chiamata: l'anteprima non serve piu' (il riquadro resta).
        this._stopPreview(false);
        if (mode !== this._vmode) this._closeDecoder();
      }
      this._vmode = mode;
      this._startMic();
      this._state = "live";
      this._render();
    } else if (ev.a) {
      this._play(ev.a);
    } else if (ev.h) {
      this._onH264(ev);
    } else if (ev.v) {
      this._showFrame(ev.v);
    } else if (ev.e) {
      this._cleanup("Chiamata terminata");
    }
  }

  _resample(input, from, to) {
    if (from === to) return input;
    const n = Math.max(1, Math.round((input.length * to) / from));
    const out = new Float32Array(n);
    const step = from / to;
    for (let i = 0; i < n; i++) {
      const pos = i * step;
      const k = Math.floor(pos);
      const frac = pos - k;
      const a = input[Math.min(k, input.length - 1)];
      const b = input[Math.min(k + 1, input.length - 1)];
      out[i] = a + (b - a) * frac;
    }
    return out;
  }

  _play(b64) {
    const ctx = this._ctx;
    if (!ctx || !this._rate) return;
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    const pcm = new Int16Array(bytes.buffer, 0, bytes.length >> 1);
    const raw = new Float32Array(pcm.length);
    for (let i = 0; i < pcm.length; i++) raw[i] = pcm[i] / 32768;
    const samples = this._resample(raw, this._rate, ctx.sampleRate);
    const buf = ctx.createBuffer(1, samples.length, ctx.sampleRate);
    buf.getChannelData(0).set(samples);
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(ctx.destination);
    const now = ctx.currentTime;
    if (this._nextPlay < now + 0.02) {
      this._nextPlay = now + 0.12; // si e' svuotato il buffer: ne ricostruisce un poco
    } else if (this._nextPlay > now + 0.8) {
      return; // troppo in ritardo: scarta per riallinearsi
    }
    src.start(this._nextPlay);
    this._nextPlay += buf.duration;
  }

  async _startMic() {
    const ctx = this._ctx;
    if (!ctx || !this._stream || this._micNode) return;
    const source = ctx.createMediaStreamSource(this._stream);
    const mute = ctx.createGain();
    mute.gain.value = 0;
    mute.connect(ctx.destination);
    let node = null;
    try {
      if (ctx.audioWorklet && window.AudioWorkletNode) {
        const url = URL.createObjectURL(new Blob([MIC_WORKLET], { type: "application/javascript" }));
        await ctx.audioWorklet.addModule(url);
        URL.revokeObjectURL(url);
        node = new AudioWorkletNode(ctx, "sip-mic");
        node.port.onmessage = (e) => this._onMic(e.data);
      }
    } catch (err) {
      node = null;
    }
    if (!node) {
      // Browser vecchi: metodo piu' datato ma equivalente.
      node = ctx.createScriptProcessor(2048, 1, 1);
      node.onaudioprocess = (e) => this._onMic(new Float32Array(e.inputBuffer.getChannelData(0)));
    }
    if (this._state === "idle") return;
    source.connect(node);
    node.connect(mute);
    this._micSource = source;
    this._micNode = node;
  }

  _onMic(chunk) {
    if (this._state !== "live" || !this._rate) return;
    this._micChunks.push(chunk);
    this._micLength += chunk.length;
    const ctx = this._ctx;
    if (!ctx || this._micLength < ctx.sampleRate * MIC_BLOCK_SECONDS) return;
    const all = new Float32Array(this._micLength);
    let pos = 0;
    this._micChunks.forEach((part) => {
      all.set(part, pos);
      pos += part.length;
    });
    this._micChunks = [];
    this._micLength = 0;
    const low = this._resample(all, ctx.sampleRate, this._rate);
    const pcm = new Int16Array(low.length);
    for (let i = 0; i < low.length; i++) {
      pcm[i] = Math.max(-32768, Math.min(32767, Math.round(low[i] * 32767)));
    }
    const bytes = new Uint8Array(pcm.buffer);
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    try {
      this._hass.connection.sendMessage({
        type: "sip/stream_audio",
        entry_id: this._config.entry_id,
        audio: btoa(bin),
      });
    } catch (err) {
      /* collegamento caduto: lo gestisce la chiusura della chiamata */
    }
  }

  async _sendDtmf(digits) {
    try {
      await this._hass.callService(
        "sip", "send_dtmf", { digits }, { entity_id: this._config.media_player }
      );
    } catch (err) {
      this._render(`Errore DTMF: ${err.message || err}`);
    }
  }

  async _decline() {
    this._stopPreview(true);
    try {
      await this._hass.callService("sip", "hangup", {}, { entity_id: this._config.media_player });
    } catch (err) {
      this._render(`Errore: ${err.message || err}`);
      return;
    }
    this._incoming = false;
    this._render("Chiamata rifiutata");
  }

  async _stop() {
    const c = this._config;
    try {
      await this._hass.callService("sip", "hangup", {}, { entity_id: c.media_player });
      await this._hass.callWS({ type: "sip/stream_close", entry_id: c.entry_id });
    } catch (err) {
      /* si chiude comunque */
    }
    this._cleanup("Chiamata terminata");
  }

  _cleanup(message) {
    this._stopPreview(false);
    if (this._unsub) {
      try {
        this._unsub();
      } catch (err) {
        /* gia' chiuso */
      }
      this._unsub = null;
    }
    if (this._micNode) {
      try {
        this._micNode.disconnect();
        if (this._micSource) this._micSource.disconnect();
      } catch (err) {
        /* gia' scollegato */
      }
      this._micNode.onaudioprocess = null;
      if (this._micNode.port) this._micNode.port.onmessage = null;
    }
    if (this._stream) this._stream.getTracks().forEach((t) => t.stop());
    this._micNode = null;
    this._micSource = null;
    this._stream = null;
    this._rate = 0;
    this._state = "idle";
    this._render(message);
    this._hideVideo();
  }

  disconnectedCallback() {
    if (this._ringTimer) {
      clearInterval(this._ringTimer);
      this._ringTimer = null;
    }
    if (this._unsub || this._stream) this._cleanup("");
    else this._stopPreview(true);
  }
}
customElements.define("sip-webrtc-card", SipWebrtcCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "sip-webrtc-card",
  name: "SIP WebRTC",
  description: "Parla, ascolta e guarda una chiamata SIP dal browser, anche in arrivo",
});
