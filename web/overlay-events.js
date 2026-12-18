/* Cliente leve de eventos em tempo real (/ws/events) com fallback automático para polling.
   Usa WebSocket em vez de EventSource HTTP/1.1 para não consumir o limite de 6 sockets
   HTTP por origem no Chromium/CEF do OBS quando vários Browser Sources estão abertos. */
(function () {
    'use strict';

    function subscribe(topic, onData, options) {
        const opts = options || {};
        const fallback = typeof opts.fallback === 'function' ? opts.fallback : null;
        const fallbackMs = Math.max(250, Number(opts.fallbackIntervalMs) || 2000);
        const onStateChange = typeof opts.onStateChange === 'function' ? opts.onStateChange : null;
        const params = new URLSearchParams({ topics: topic });
        if (opts.source) params.set('source', opts.source);

        let ws = null;
        let fallbackTimer = null;
        let reconnectTimer = null;
        let retryMs = 1000;
        let closed = false;

        function startFallback() {
            if (!fallback || fallbackTimer || closed) return;
            fallbackTimer = setInterval(() => {
                if (!document.hidden) fallback();
            }, fallbackMs);
        }

        function onVisibilityChange() {
            if (!closed && !document.hidden && fallback) {
                fallback();
            }
        }

        function stopFallback() {
            if (!fallbackTimer) return;
            clearInterval(fallbackTimer);
            fallbackTimer = null;
        }

        if (typeof window.WebSocket !== 'function') {
            if (onStateChange) onStateChange(false);
            startFallback();
            return { close() { closed = true; stopFallback(); } };
        }

        function connect() {
            if (closed) return;
            const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
            const url = proto + location.host + '/ws/events?' + params.toString();
            try {
                ws = new WebSocket(url);
            } catch (_) {
                if (onStateChange) onStateChange(false);
                startFallback();
                scheduleReconnect();
                return;
            }
            ws.onopen = () => {
                retryMs = 1000;
                stopFallback();
                if (onStateChange) onStateChange(true);
            };
            ws.onmessage = (ev) => {
                stopFallback();
                if (onStateChange) onStateChange(true);
                try {
                    const msg = JSON.parse(ev.data);
                    if (msg && msg.event === topic) {
                        onData(msg.data);
                    }
                } catch (_) {}
            };
            ws.onclose = () => {
                ws = null;
                if (closed) return;
                if (onStateChange) onStateChange(false);
                startFallback();
                scheduleReconnect();
            };
            ws.onerror = () => {
                try { if (ws) ws.close(); } catch (_) {}
            };
        }

        function scheduleReconnect() {
            if (closed || reconnectTimer) return;
            reconnectTimer = setTimeout(() => {
                reconnectTimer = null;
                retryMs = Math.min(8000, Math.round(retryMs * 1.5));
                connect();
            }, retryMs);
        }

        function cleanup() {
            closed = true;
            stopFallback();
            document.removeEventListener('visibilitychange', onVisibilityChange);
            if (reconnectTimer) {
                clearTimeout(reconnectTimer);
                reconnectTimer = null;
            }
            if (ws) {
                try { ws.onclose = null; ws.close(); } catch (_) {}
                ws = null;
            }
        }

        document.addEventListener('visibilitychange', onVisibilityChange);
        window.addEventListener('pagehide', cleanup);
        window.addEventListener('beforeunload', cleanup);
        connect();

        return { close: cleanup };
    }

    window.RnpEvents = { subscribe };
})();
