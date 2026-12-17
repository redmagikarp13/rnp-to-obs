"""Scripts e estilos compartilhados entre os overlays OBS e o painel."""
PCM_AUDIO_SCRIPT = """
<script>
    (function startWebAudioPcm() {
        const urlParams = new URLSearchParams(window.location.search);
        if (urlParams.get('audio') === '0' || urlParams.get('muted') === '1' || (window.self !== window.top)) {
            return;
        }

        let audioCtx = null;
        let nextStartTime = 0;
        let monitorGain = null;
        let pageHidden = false;
        // --- Diagnostico da ponta de reproducao (Plano A, lado do ouvinte) ---
        // 'rearmar_colado' conta quantas vezes o agendamento caiu em underrun e
        // precisou re-arma o colchao: cada um e um gap AUdivel naquele player. e a
        // unica conta que separa 'chegou irregular do servidor' de 'aqui picotou'.
        // 'play_ratio' compara o avanco do AudioContext com o relogio de parede:
        // desvio estavel = drift de clock entre captura e reproducao (§6.3.5 do note),
        // que é precisamente o perfil de um stutter CONSTANTE e igual em todos.
        const PB = {chunks: 0, rearmar_colado: 0, rearmar_adiantado: 0,
                    chegadas: [], gaps: 0, t_ultimo: 0,
                    ctx_i: 0, w_i: 0, ctx_f: 0, w_f: 0};
        window._rnpPlayback = PB;
        function relatarPlayback() {
            const agora = performance.now();
            const v = PB.chegadas.slice().sort((a, b) => a - b), n = v.length;
            const dados = {client: location.pathname, chunks: PB.chunks,
                           rearmar_colado: PB.rearmar_colado,
                           rearmar_adiantado: PB.rearmar_adiantado,
                           gaps_gt_60ms: PB.gaps};
            if (n) {
                dados.mediana_ms = +v[n >> 1].toFixed(1);
                dados.p95_ms = +v[Math.min(n - 1, Math.floor(n * 0.95))].toFixed(1);
                dados.max_ms = +v[n - 1].toFixed(1);
                dados.amostras = n;
            }
            const spanCtx = PB.ctx_f - PB.ctx_i, spanParede = PB.w_f - PB.w_i;
            if (spanCtx > 0 && spanParede > 0) dados.play_ratio = +(spanCtx / spanParede).toFixed(4);
            if (audioCtx) dados.lead_ms = Math.round((nextStartTime - audioCtx.currentTime) * 1000);
            // Janela movel: cada relato traz os ultimos 2 s, para a serie temporal
            // aparecer no /api/status em vez de uma media acumulada que esconde rajadas.
            PB.chegadas.length = 0; PB.gaps = 0;
            PB.rearmar_colado = 0; PB.rearmar_adiantado = 0;
            try {
                fetch('/api/pcm_playback', {method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(dados)});
            } catch (e) {}
        }
        // Roda tambem sem chunks: se a chegada parar, o silencio precisa aparecer.
        setInterval(relatarPlayback, 2000);
        // Colchão de reprodução (jitter buffer): mantemos os chunks agendados ~TARGET_LEAD
        // à frente do relógio de áudio para absorver o jitter de chegada (rede LAN,
        // event-loop do servidor, rajadas do WebSocket). Sem isto, qualquer chunk que
        // chega um pouco atrasado cola no currentTime e gera um gap/underrun audível
        // (stutter). 0,12 s equilibra suavidade e latência (chunks de ~42,7 ms).
        const TARGET_LEAD = 0.12;

        // O áudio NÃO pode parar quando a janela é minimizada/fica inativa: o monitor
        // local (dock /control) e o master (/stage no OBS) precisam tocar continuamente.
        // Por isso NÃO suspendemos mais o grafo de áudio ao ocultar. Apenas, ao voltar
        // para o primeiro plano, reconectamos ao vivo (nextStartTime=0) para não
        // reproduzir em rajada chunks que possam ter chegado atrasados no período oculto.
        document.addEventListener('visibilitychange', () => {
            pageHidden = document.hidden;
            if (!document.hidden && audioCtx) {
                nextStartTime = 0;
                if (audioCtx.state === 'suspended') audioCtx.resume();
            }
        });

        function getAudioContext() {
            if (!audioCtx) {
                audioCtx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: 48000 });
                monitorGain = audioCtx.createGain();
                monitorGain.gain.setValueAtTime(1.0, audioCtx.currentTime);
                monitorGain.connect(audioCtx.destination);
            }
            if (audioCtx.state === 'suspended') {
                audioCtx.resume();
            }
            return audioCtx;
        }

        function connectWs() {
            const ctx = getAudioContext();
            const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws/pcm_out');
            ws.binaryType = 'arraybuffer';

            ws.onmessage = (event) => {
                if (typeof event.data === 'string') {
                    try {
                        const msg = JSON.parse(event.data);
                        if (msg.type === 'speakers' && window.onSpeakersUpdate) {
                            window.onSpeakersUpdate(msg.speakers);
                        }
                    } catch(e) {}
                    return;
                }
                // Áudio toca mesmo com a janela oculta/minimizada (o monitor do dock e
                // o master do /stage não podem parar). O backlog é contido pelas redes
                // de segurança abaixo, que reconectam nextStartTime ao vivo se derivar.
                const ctx = getAudioContext();
                const agoraPb = performance.now();
                if (PB.t_ultimo) {
                    const d = agoraPb - PB.t_ultimo;
                    PB.chegadas.push(d);
                    if (PB.chegadas.length > 4096) PB.chegadas.shift();
                    if (d > 60) PB.gaps++;
                } else {
                    PB.ctx_i = ctx.currentTime; PB.w_i = agoraPb / 1000;
                }
                PB.t_ultimo = agoraPb; PB.ctx_f = ctx.currentTime; PB.w_f = agoraPb / 1000;
                PB.chunks++;
                const float32Data = new Float32Array(event.data);
                const audioBuffer = ctx.createBuffer(1, float32Data.length, 48000);
                audioBuffer.copyToChannel(float32Data, 0);

                const bufferSource = ctx.createBufferSource();
                bufferSource.buffer = audioBuffer;
                bufferSource.connect(monitorGain);

                const currentTime = ctx.currentTime;
                // Mantém o colchão: se estamos quase colados no relógio (início, ou um
                // chunk atrasou), re-arma TARGET_LEAD à frente em vez de colar no
                // currentTime — assim o próximo trecho já entra com folga e não picota.
                if (nextStartTime < currentTime + 0.02) {
                    PB.rearmar_colado++;
                    nextStartTime = currentTime + TARGET_LEAD;
                }
                // Rede de segurança: se nextStartTime disparou muito à frente (ex.: após
                // resume sem reset, ou burst de chunks), reconecta ao vivo preservando o colchão.
                if (nextStartTime - currentTime > 0.5) {
                    PB.rearmar_adiantado++;
                    nextStartTime = currentTime + TARGET_LEAD;
                }
                bufferSource.onended = () => {
                    try { bufferSource.disconnect(); } catch (e) {}
                };
                bufferSource.start(nextStartTime);
                nextStartTime += audioBuffer.duration;

                if (window.onAudioPcmChunk) {
                    let peak = 0;
                    for (let i = 0; i < float32Data.length; i++) {
                        const val = Math.abs(float32Data[i]);
                        if (val > peak) peak = val;
                    }
                    window.onAudioPcmChunk(peak);
                }
            };

            ws.onclose = () => {
                setTimeout(connectWs, 2000);
            };
        }

        window.setLocalMonitorVolume = function(vol) {
            const ctx = getAudioContext();
            if (monitorGain) {
                monitorGain.gain.setValueAtTime(vol, ctx.currentTime);
            }
        };

        connectWs();
        window.addEventListener('load', () => getAudioContext());
        document.addEventListener('click', () => getAudioContext());
    })();
</script>
"""

CAM_FORMAT_CSS = """
        /* Formatos de câmera (data-camfmt no wrapper): proporção e ajuste da imagem. */
        [data-camfmt="esticado"] > video, [data-camfmt="esticado"] > img { object-fit: fill !important; }
        /* original/auto: a moldura ABRAÇA o conteúdo — contain (sem corte), fundo
           transparente e proporção real definida inline pelo JS (videoWidth/Height).
           Especificidade alta (.wrap[data-camfmt] > video) para vencer o object-fit:cover
           e o background:#090d16 base de .stage-cam-wrap/.cam-card/.libras-card. */
        .stage-cam-wrap[data-camfmt="original"] > video, .stage-cam-wrap[data-camfmt="original"] > img,
        .cam-card[data-camfmt="original"] > video, .cam-card[data-camfmt="original"] > img,
        .libras-card[data-camfmt="original"] > video, .libras-card[data-camfmt="original"] > img,
        .stage-cam-wrap[data-camfmt="auto"] > video, .stage-cam-wrap[data-camfmt="auto"] > img,
        .cam-card[data-camfmt="auto"] > video, .cam-card[data-camfmt="auto"] > img,
        .libras-card[data-camfmt="auto"] > video, .libras-card[data-camfmt="auto"] > img {
            width: 100% !important;
            height: 100% !important;
            object-fit: contain !important;
            border-radius: inherit !important;
            display: block;
        }
        .stage-cam-wrap[data-camfmt="original"], .cam-card[data-camfmt="original"], .libras-card[data-camfmt="original"],
        .stage-cam-wrap[data-camfmt="auto"], .cam-card[data-camfmt="auto"], .libras-card[data-camfmt="auto"] {
            background: transparent !important;
        }
        [data-camfmt="retrato"] > video, [data-camfmt="retrato"] > img,
        [data-camfmt="paisagem"] > video, [data-camfmt="paisagem"] > img,
        [data-camfmt="quadrada"] > video, [data-camfmt="quadrada"] > img {
            width: 100% !important;
            height: 100% !important;
            object-fit: cover !important;
            border-radius: inherit !important;
            display: block;
        }
        .stage-cam-wrap[data-camfmt="retrato"], .cam-card[data-camfmt="retrato"] {
            aspect-ratio: 9 / 16; flex: 0 1 auto; max-width: 100%; max-height: 100%;
        }
        .stage-cam-wrap[data-camfmt="paisagem"], .cam-card[data-camfmt="paisagem"] {
            aspect-ratio: 16 / 9; flex: 0 1 auto; max-width: 100%; max-height: 100%;
        }
        .stage-cam-wrap[data-camfmt="quadrada"], .cam-card[data-camfmt="quadrada"] {
            aspect-ratio: 1 / 1; flex: 0 1 auto; max-width: 100%; max-height: 100%;
        }
        /* Equalização de Câmeras em Coluna e Linha do Palco Composto:
           margin: 0 permite que justify-content: center + gap: 10px agrupem as
           câmeras juntas a partir do centro, sem espalhar espaços vazios entre elas. */
        .cameras-column .stage-cam-wrap {
            flex: 0 0 auto !important;
            max-width: 100% !important;
            max-height: 100% !important;
            min-height: 0 !important;
            min-width: 0 !important;
            margin: 0 !important;
        }
        .cameras-row .stage-cam-wrap {
            flex: 0 0 auto !important;
            max-width: 100% !important;
            max-height: 100% !important;
            min-height: 0 !important;
            min-width: 0 !important;
            margin: 0 !important;
        }
        /* A moldura abraça o conteúdo com precisão pixel-perfect */
        .cam-card, .libras-card {
            margin: auto;
            max-width: 100%;
            max-height: 100%;
        }
        .stage-cam-wrap {
            margin: 0;
            max-width: 100%;
            max-height: 100%;
        }
"""

SPEAKING_CSS = """
/* Sinalização de quem está falando, aplicada à name-tag EXISTENTE (sem segundo elemento). */
.name-tag.is-speaking {
    border-color: #22c55e !important;
    box-shadow: 0 0 0 1px rgba(34, 197, 94, .7), 0 0 14px rgba(34, 197, 94, .55) !important;
}
.name-tag.is-speaking::after {
    content: '';
    width: 7px; height: 7px; border-radius: 50%;
    background: #22c55e;
    box-shadow: 0 0 8px #22c55e;
    animation: pulseLive 1.2s infinite;
    margin-left: 2px;
}
@keyframes pulseLive {
    0%, 100% { transform: scale(1); opacity: 1; }
    50% { transform: scale(1.3); opacity: 0.6; }
}
"""

NAME_TAG_CSS = """
.name-tag.style-glass {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: rgba(15, 23, 42, 0.85);
    backdrop-filter: blur(10px);
    -webkit-backdrop-filter: blur(10px);
    border: 1px solid rgba(255, 255, 255, 0.2);
    padding: 5px 12px;
    border-radius: 8px;
    color: #ffffff;
    font-size: 13px;
    font-weight: 700;
    box-shadow: 0 4px 12px rgba(0,0,0,0.6);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-glass::before {
    content: '';
    display: inline-block;
    width: 7px;
    height: 7px;
    background: #38bdf8;
    border-radius: 50%;
}

.name-tag.style-pill {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: #0f172a;
    border: 2px solid #38bdf8;
    padding: 4px 14px;
    border-radius: 24px;
    color: #ffffff;
    font-size: 12.5px;
    font-weight: 800;
    box-shadow: 0 4px 14px rgba(56, 189, 248, 0.4);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-pill::before {
    content: 'LIVE';
    font-size: 9px;
    font-weight: 800;
    background: #ef4444;
    color: #fff;
    padding: 1px 4px;
    border-radius: 4px;
}

.name-tag.style-minimal {
    position: absolute;
    bottom: 0;
    left: 0;
    width: 100%;
    background: rgba(0, 0, 0, 0.85);
    padding: 5px 12px;
    color: #f1f5f9;
    font-size: 12px;
    font-weight: 600;
    border-top: 1px solid rgba(255, 255, 255, 0.1);
    z-index: 10;
}

.name-tag.style-glow {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: linear-gradient(135deg, rgba(14, 165, 233, 0.95), rgba(99, 102, 241, 0.95));
    padding: 5px 12px;
    border-radius: 6px;
    color: #ffffff;
    font-size: 13px;
    font-weight: 800;
    text-shadow: 0 1px 3px rgba(0,0,0,0.5);
    box-shadow: 0 4px 16px rgba(14, 165, 233, 0.5);
    z-index: 10;
}

.name-tag.style-ifes {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: #f7f5ee;
    border: 1.5px solid rgba(16, 124, 65, 0.45);
    padding: 4px 12px;
    border-radius: 8px;
    color: #142217;
    font-size: 12.5px;
    font-weight: 800;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
    display: flex;
    align-items: center;
    gap: 7px;
    z-index: 10;
}
.name-tag.style-ifes::before {
    content: '';
    display: inline-block;
    width: 8px;
    height: 8px;
    background: #c8102e;
    border-radius: 2px;
    box-shadow: 0 0 4px rgba(200, 16, 46, 0.7);
}

.name-tag.style-ifes-dark {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: linear-gradient(135deg, rgba(20, 32, 25, 0.96), rgba(12, 20, 15, 0.96));
    border: 1.5px solid rgba(74, 222, 128, 0.55);
    padding: 4px 12px;
    border-radius: 8px;
    color: #f0fdf4;
    font-size: 12.5px;
    font-weight: 800;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.6), 0 0 12px rgba(16, 124, 65, 0.35);
    display: flex;
    align-items: center;
    gap: 7px;
    z-index: 10;
}
.name-tag.style-ifes-dark::before {
    content: '';
    display: inline-block;
    width: 8px;
    height: 8px;
    background: #e5223a;
    border-radius: 2px;
    box-shadow: 0 0 6px rgba(229, 34, 58, 0.8);
}

.name-tag.style-broadcast {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: linear-gradient(90deg, #090e17 0%, #1e293b 100%);
    border-left: 4px solid #ef4444;
    border-top: 1px solid rgba(255, 255, 255, 0.15);
    border-right: 1px solid rgba(255, 255, 255, 0.15);
    border-bottom: 1px solid rgba(255, 255, 255, 0.15);
    padding: 4px 12px;
    border-radius: 4px;
    color: #f8fafc;
    font-size: 12px;
    font-weight: 900;
    letter-spacing: 0.4px;
    text-transform: uppercase;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.7);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-broadcast::before {
    content: '●';
    color: #ef4444;
    font-size: 10px;
}

.name-tag.style-cyber {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: rgba(10, 14, 26, 0.95);
    border: 1.5px solid #06b6d4;
    clip-path: polygon(0 0, calc(100% - 8px) 0, 100% 8px, 100% 100%, 8px 100%, 0 calc(100% - 8px));
    padding: 5px 14px;
    color: #67e8f9;
    font-size: 12px;
    font-weight: 800;
    letter-spacing: 0.5px;
    box-shadow: 0 0 14px rgba(6, 182, 212, 0.5);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-cyber::before {
    content: '▲';
    font-size: 9px;
    color: #f43f5e;
}

.name-tag.style-gradient {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: linear-gradient(135deg, #8b5cf6 0%, #ec4899 50%, #f97316 100%);
    padding: 5px 14px;
    border-radius: 20px;
    border: 1px solid rgba(255, 255, 255, 0.35);
    color: #ffffff;
    font-size: 12px;
    font-weight: 800;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.4);
    box-shadow: 0 4px 16px rgba(236, 72, 153, 0.45);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-gradient::before {
    content: '★';
    font-size: 10px;
    color: #fef08a;
}

.name-tag.style-frosted {
    position: absolute;
    bottom: 10px;
    left: 10px;
    background: rgba(255, 255, 255, 0.88);
    backdrop-filter: blur(12px);
    -webkit-backdrop-filter: blur(12px);
    border: 1px solid rgba(0, 0, 0, 0.12);
    padding: 5px 12px;
    border-radius: 8px;
    color: #0f172a;
    font-size: 12.5px;
    font-weight: 800;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.25);
    display: flex;
    align-items: center;
    gap: 6px;
    z-index: 10;
}
.name-tag.style-frosted::before {
    content: '';
    display: inline-block;
    width: 7px;
    height: 7px;
    background: #0284c7;
    border-radius: 50%;
}

.libras-badge-overlay {
    position: absolute;
    top: 8px;
    right: 8px;
    background: linear-gradient(135deg, #06b6d4, #0284c7);
    color: #ffffff;
    font-size: 11px;
    font-weight: 800;
    padding: 3px 8px;
    border-radius: 6px;
    box-shadow: 0 2px 8px rgba(6, 182, 212, 0.6);
    display: flex;
    align-items: center;
    gap: 4px;
    z-index: 20;
    text-transform: uppercase;
    letter-spacing: 0.3px;
}

/* LIVE HEALTH MONITOR STYLES */
.live-pulse-dot {
    width: 8px;
    height: 8px;
    background: #10b981;
    border-radius: 50%;
    display: inline-block;
    box-shadow: 0 0 8px #10b981;
    animation: pulseLive 1.5s infinite;
}
@keyframes pulseLive {
    0%, 100% { transform: scale(1); opacity: 1; }
    50% { transform: scale(1.3); opacity: 0.6; }
}
.source-health-pill {
    background: rgba(11, 17, 32, 0.7);
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 8px;
    padding: 5px 8px;
    display: flex;
    align-items: center;
    gap: 8px;
    transition: all 0.25s ease;
}
.source-health-pill.is-active {
    border-color: rgba(16, 185, 129, 0.4);
    background: rgba(16, 185, 129, 0.08);
}
.pill-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    flex-shrink: 0;
}
.pill-dot.connected { background: #10b981; box-shadow: 0 0 6px #10b981; }
.pill-dot.disconnected { background: #64748b; }
.pill-dot.connecting { background: #eab308; box-shadow: 0 0 6px #eab308; }
.pill-dot.alert { background: #ef4444; box-shadow: 0 0 6px #ef4444; }
.pill-info { display: flex; flex-direction: column; line-height: 1.15; }
.pill-name { font-size: 10px; color: #94a3b8; font-weight: 700; text-transform: uppercase; letter-spacing: 0.4px; }
.pill-state { font-size: 11px; color: #f8fafc; font-weight: 800; }
"""

CHAT_THEMES_CSS = """
* { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Outfit', sans-serif; }
html, body {
    background: transparent !important;
    width: 100vw;
    height: 100vh;
    overflow: hidden;
}
#chat-container {
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    justify-content: flex-end;
    padding: 20px 14px;
    gap: 10px;
}

.font-small .chat-user { font-size: 13px !important; }
.font-small .chat-text { font-size: 13px !important; }
.font-medium .chat-user { font-size: 15px !important; }
.font-medium .chat-text { font-size: 15.5px !important; }
.font-large .chat-user { font-size: 18px !important; }
.font-large .chat-text { font-size: 19px !important; }

@keyframes chatSlideIn {
    from { opacity: 0; transform: translateY(18px) scale(0.96); }
    to { opacity: 1; transform: translateY(0) scale(1); }
}

.source-badge {
    font-size: 9.5px;
    font-weight: 800;
    padding: 2px 6px;
    border-radius: 4px;
    display: inline-flex;
    align-items: center;
    gap: 3px;
    text-transform: uppercase;
}
.source-rnp { background: rgba(56, 189, 248, 0.2); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.4); }
.source-yt { background: rgba(239, 68, 68, 0.2); color: #ef4444; border: 1px solid rgba(239, 68, 68, 0.4); }

.theme-glass .chat-card {
    background: rgba(15, 23, 42, 0.88);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    border: 1px solid rgba(255, 255, 255, 0.18);
    box-shadow: 0 4px 16px rgba(0, 0, 0, 0.45);
    border-radius: 12px;
    padding: 10px 14px;
    animation: chatSlideIn 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-glass .chat-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.theme-glass .chat-user { font-weight: 800; color: #38bdf8; letter-spacing: 0.2px; text-shadow: 0 1px 2px rgba(0,0,0,0.8); display: flex; align-items: center; gap: 6px; }
.theme-glass .chat-time { font-size: 11px; color: #94a3b8; font-weight: 500; }
.theme-glass .chat-text { color: #ffffff; font-weight: 500; line-height: 1.45; text-shadow: 0 1px 2px rgba(0,0,0,0.7); }

.theme-streamer .chat-card {
    background: #18181b;
    border-left: 4px solid #a855f7;
    border-radius: 8px;
    padding: 10px 14px;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.6);
    display: flex;
    gap: 10px;
    animation: chatSlideIn 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-streamer .chat-avatar {
    width: 34px;
    height: 34px;
    border-radius: 50%;
    background: linear-gradient(135deg, #a855f7, #ec4899);
    color: #fff;
    display: flex;
    align-items: center;
    justify-content: center;
    font-weight: 800;
    font-size: 13px;
    flex-shrink: 0;
    overflow: hidden;
}
.theme-streamer .chat-avatar img { width: 100%; height: 100%; object-fit: cover; }
.theme-streamer .chat-body { flex: 1; }
.theme-streamer .chat-header { display: flex; align-items: center; gap: 8px; margin-bottom: 2px; }
.theme-streamer .chat-user { font-weight: 800; color: #f472b6; display: flex; align-items: center; gap: 6px; }
.theme-streamer .chat-time { font-size: 10.5px; color: #71717a; }
.theme-streamer .chat-text { color: #f4f4f5; font-weight: 500; line-height: 1.4; }

.theme-broadcast .chat-card {
    background: #0f172a;
    border: 1px solid #1e293b;
    border-top: 3px solid #ef4444;
    border-radius: 4px;
    padding: 10px 16px;
    box-shadow: 0 6px 18px rgba(0,0,0,0.7);
    animation: chatSlideIn 0.25s ease-out;
}
.theme-broadcast .chat-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; border-bottom: 1px solid rgba(255,255,255,0.08); padding-bottom: 4px; }
.theme-broadcast .chat-user { font-weight: 900; color: #ffffff; text-transform: uppercase; font-size: 13px; letter-spacing: 0.5px; display: flex; align-items: center; gap: 6px; }
.theme-broadcast .chat-time { font-size: 11px; color: #94a3b8; font-weight: 700; }
.theme-broadcast .chat-text { color: #e2e8f0; font-weight: 600; line-height: 1.4; }

.theme-neon .chat-card {
    background: rgba(10, 15, 30, 0.92);
    border: 1.5px solid #06b6d4;
    border-radius: 10px;
    padding: 11px 15px;
    box-shadow: 0 0 16px rgba(6, 182, 212, 0.35), inset 0 0 8px rgba(6, 182, 212, 0.15);
    animation: chatSlideIn 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-neon .chat-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.theme-neon .chat-user { font-weight: 800; color: #22d3ee; text-shadow: 0 0 10px rgba(34, 211, 238, 0.8); display: flex; align-items: center; gap: 6px; }
.theme-neon .chat-time { font-size: 10.5px; color: #38bdf8; font-weight: 600; }
.theme-neon .chat-text { color: #ffffff; font-weight: 600; line-height: 1.45; }

.theme-minimal .chat-card {
    background: linear-gradient(90deg, rgba(0,0,0,0.85) 0%, rgba(0,0,0,0.5) 75%, transparent 100%);
    padding: 8px 14px;
    border-left: 3px solid #38bdf8;
    animation: chatSlideIn 0.3s ease-out;
}
.theme-minimal .chat-header { display: flex; align-items: center; gap: 8px; margin-bottom: 2px; }
.theme-minimal .chat-user { font-weight: 800; color: #38bdf8; text-shadow: 0 2px 4px rgba(0,0,0,0.9); display: flex; align-items: center; gap: 6px; }
.theme-minimal .chat-time { font-size: 11px; color: #cbd5e1; text-shadow: 0 1px 3px rgba(0,0,0,0.9); }
.theme-minimal .chat-text { color: #ffffff; font-weight: 600; text-shadow: 0 2px 6px rgba(0,0,0,0.95); line-height: 1.4; }

.theme-bubbles .chat-card {
    background: #313338;
    border-radius: 18px 18px 18px 4px;
    padding: 10px 16px;
    max-width: 90%;
    align-self: flex-start;
    box-shadow: 0 4px 10px rgba(0,0,0,0.3);
    animation: chatSlideIn 0.25s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-bubbles .chat-header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 3px; }
.theme-bubbles .chat-user { font-weight: 800; color: #5865f2; display: flex; align-items: center; gap: 6px; }
.theme-bubbles .chat-time { font-size: 10px; color: #949ba4; }
.theme-bubbles .chat-text { color: #dbdee1; font-weight: 500; line-height: 1.4; }

.chat-text {
    overflow-wrap: anywhere !important;
    word-break: break-word !important;
    white-space: pre-wrap !important;
}

.theme-ifes .chat-card {
    background: #f7f5ee;
    border: 1.5px solid rgba(16, 124, 65, 0.45);
    border-radius: 10px;
    padding: 10px 14px;
    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.25);
    animation: chatSlideIn 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-ifes .chat-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.theme-ifes .chat-user { font-weight: 800; color: #107c41; letter-spacing: 0.2px; display: flex; align-items: center; gap: 6px; }
.theme-ifes .chat-time { font-size: 11px; color: #52795d; font-weight: 600; }
.theme-ifes .chat-text { color: #142217; font-weight: 600; line-height: 1.4; }
.theme-ifes .source-rnp { background: #e2ebd8; color: #107c41; border: 1px solid #107c41; }
.theme-ifes .source-yt { background: #fbe9eb; color: #c8102e; border: 1px solid #c8102e; }

.theme-ifes-dark .chat-card {
    background: rgba(17, 26, 21, 0.95);
    border: 1.5px solid rgba(16, 124, 65, 0.55);
    border-radius: 10px;
    padding: 10px 14px;
    box-shadow: 0 4px 18px rgba(0, 0, 0, 0.6), 0 0 12px rgba(16, 124, 65, 0.25);
    animation: chatSlideIn 0.3s cubic-bezier(0.16, 1, 0.3, 1);
}
.theme-ifes-dark .chat-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 4px; }
.theme-ifes-dark .chat-user { font-weight: 800; color: #86efac; letter-spacing: 0.2px; text-shadow: 0 0 8px rgba(34, 197, 94, 0.4); display: flex; align-items: center; gap: 6px; }
.theme-ifes-dark .chat-time { font-size: 11px; color: #94a3b8; font-weight: 500; }
.theme-ifes-dark .chat-text { color: #f0fdf4; font-weight: 500; line-height: 1.45; }
.theme-ifes-dark .source-rnp { background: rgba(16, 124, 65, 0.3); color: #86efac; border: 1px solid #22c55e; }
.theme-ifes-dark .source-yt { background: rgba(200, 16, 46, 0.3); color: #fca5a5; border: 1px solid #e5223a; }

.chat-poll-box {
    margin-top: 6px;
    padding: 8px 10px;
    border-radius: 8px;
    background: rgba(0, 0, 0, 0.2);
    border: 1px solid rgba(255, 255, 255, 0.12);
    display: flex;
    flex-direction: column;
    gap: 6px;
}
.theme-ifes .chat-poll-box {
    background: rgba(16, 124, 65, 0.08);
    border-color: rgba(16, 124, 65, 0.25);
}
.theme-ifes-dark .chat-poll-box {
    background: rgba(16, 124, 65, 0.18);
    border-color: rgba(74, 222, 128, 0.3);
}
.chat-poll-title {
    font-weight: 800;
    font-size: 12px;
    display: flex;
    align-items: center;
    gap: 5px;
    opacity: 0.95;
}
.chat-poll-item {
    display: flex;
    flex-direction: column;
    gap: 2px;
}
.chat-poll-item-header {
    display: flex;
    justify-content: space-between;
    font-size: 11.5px;
    font-weight: 700;
}
.chat-poll-bar {
    width: 100%;
    height: 6px;
    background: rgba(0, 0, 0, 0.25);
    border-radius: 3px;
    overflow: hidden;
}
.theme-ifes .chat-poll-bar {
    background: #e0dcd0;
}
.chat-poll-fill {
    height: 100%;
    background: linear-gradient(90deg, #107c41, #22c55e);
    border-radius: 3px;
    transition: width 0.35s ease;
}
"""

