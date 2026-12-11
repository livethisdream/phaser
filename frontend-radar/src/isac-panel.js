/**
 * isac-panel.js — the ISAC (joint radar/comms) controls and Comms tab.
 *
 * Builds its own DOM rather than living in index.html: main.js calls it only
 * when ISAC_BUILD is true, which Vite folds to false for the GitHub Pages
 * demo, so that build carries none of it (docs/isac-plan.md; deploy-pages.yml
 * checks). Shown only when the backend or the browser simulator reports
 * `isac_modes`; a kit does not until the hardware Tx path exists (I4).
 */

const MOD_LABELS = { off: 'Off', dbpsk: 'DBPSK' };

function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
        if (k === 'text') node.textContent = v;
        else if (v === true) node.setAttribute(k, '');
        else if (v !== false && v != null) node.setAttribute(k, v);
    }
    children.forEach((c) => node.append(c));
    return node;
}

// Here, not in style.css, so the Pages build's stylesheet carries none of it.
const STYLE = `
.isac-layout { display: flex; gap: 1rem; width: 100%; height: 100%; }
.isac-chart { flex: 1 1 auto; min-width: 0; height: 100%; }
.isac-readout { flex: 0 0 13rem; display: flex; flex-direction: column; gap: 0.5rem; overflow-y: auto; padding: 0.5rem 0; }
.isac-note { font-size: 0.85rem; opacity: 0.75; margin: 0.25rem 0 0; }
@media (max-width: 800px) { .isac-layout { flex-direction: column; } .isac-readout { flex-basis: auto; } }
`;

// "-0.0" reads as a reading; a value that rounds to zero prints unsigned.
const fmt = (v, digits, unit = '') => {
    if (v == null || !Number.isFinite(v)) return '--';
    const s = v.toFixed(digits);
    return `${Number(s) === 0 ? (0).toFixed(digits) : s}${unit}`;
};

/**
 * Must run before main.js wires the tab buttons, so the Comms tab is one of
 * them. `hooks`: layoutBase() for the plot, pushParams(partial) to send a
 * change while FMCW runs, isPlayback() to grey the rows during a recording.
 */
export function initIsacPanel(hooks) {
    document.head.append(el('style', { id: 'isac-panel-style', text: STYLE }));
    // --- Settings rows, after the simulator's Noise row ---
    const modSel = el('select', { id: 'fmcw-isac', class: 'set-ctrl' });
    const modRow = el('div', {
        class: 'set-row', id: 'fmcw-isac-row', hidden: true,
        title: 'Joint radar/comms: one DBPSK symbol on every chirp. The radar removes the symbols before its FFTs; the Comms tab decodes them. Simulator only.',
    }, [el('label', { for: 'fmcw-isac', text: 'Comms (ISAC)' }), modSel]);
    const rangeIn = el('input', {
        type: 'number', id: 'fmcw-isac-range', class: 'set-ctrl', step: '0.1', min: '0', placeholder: 'auto',
    });
    const rangeRow = el('div', {
        class: 'set-row', id: 'fmcw-isac-range-row', hidden: true,
        title: 'Which range bin the comms decoder reads, in meters. Empty: the strongest return, which on one kit is the Tx-to-Rx direct path.',
    }, [el('label', { for: 'fmcw-isac-range', text: 'Comms Range (m)' }), rangeIn]);
    const anchor = document.getElementById('fmcw-scene-noise-row');
    anchor?.after(modRow, rangeRow);

    // --- The Comms tab: constellation and link readouts ---
    // data-mode "isac" keeps setUiMode from showing it until ISAC is offered.
    const tabBtn = el('button', {
        class: 'tab-btn', 'data-target': 'tab-fmcw-isac', 'data-mode': 'isac', hidden: true,
        title: 'ISAC: the decoded symbols and the link quality', text: 'Comms',
    });
    document.querySelector('.tab-btn[data-target="tab-logs"]')?.before(tabBtn);

    const readout = el('div', { class: 'isac-readout' });
    const chartId = 'chart-fmcw-isac';
    const tab = el('div', { class: 'chart-wrapper tab-content', id: 'tab-fmcw-isac' }, [
        el('div', { class: 'isac-layout' }, [
            el('div', { id: chartId, class: 'isac-chart' }),
            readout,
        ]),
    ]);
    document.getElementById('tab-logs')?.before(tab);

    const fields = {};
    for (const [key, label] of [
        ['ber', 'Bit Error Rate'], ['errors', 'Bit Errors'], ['evm', 'EVM'], ['rate', 'Data Rate'],
        ['range', 'Comms Range'], ['offset', 'Tx/Chirp Offset'], ['lock', 'Lock'], ['rotation', 'Doppler Rotation'],
    ]) {
        fields[key] = el('span', { class: 'stat-value', text: '--' });
        readout.append(el('div', { class: 'stat-box compact' }, [el('span', { class: 'stat-label', text: label }), fields[key]]));
    }
    const note = el('p', { class: 'isac-note', text: 'Start FMCW with Comms (ISAC) on to see the decoded symbols.' });
    readout.append(note);

    const layout = () => ({
        ...hooks.layoutBase(),
        margin: { t: 20, r: 20, l: 50, b: 40 },
        xaxis: { title: { text: 'In-phase' }, range: [-2, 2], zeroline: true },
        yaxis: { title: { text: 'Quadrature' }, range: [-2, 2], zeroline: true, scaleanchor: 'x' },
    });
    window.Plotly.newPlot(chartId, [
        { x: [-1, 1], y: [0, 0], mode: 'markers', name: 'ideal',
          marker: { symbol: 'x', size: 12, color: '#888' }, hoverinfo: 'skip' },
        { x: [], y: [], mode: 'markers', name: 'symbols', marker: { size: 6, opacity: 0.8 } },
    ], layout(), { responsive: true, displayModeBar: false });
    tabBtn.addEventListener('click', () => setTimeout(() => window.Plotly.Plots.resize(chartId), 50));

    let available = false;

    function gate() {
        const off = !available || hooks.isPlayback();
        [modRow, rangeRow].forEach((row) => {
            row.classList.toggle('set-disabled', available && hooks.isPlayback());
            row.querySelectorAll('select, input').forEach((c) => { c.disabled = off; });
        });
        rangeRow.hidden = !available || modSel.value === 'off';
    }

    modSel.addEventListener('change', () => {
        gate();
        hooks.pushParams({ isac: modSel.value });
    });
    rangeIn.addEventListener('change', () => {
        const r = parseFloat(rangeIn.value);
        hooks.pushParams({ isac_range: Number.isFinite(r) && r >= 0 ? r : null });
    });

    return {
        chartId,

        /** From get_fmcw_radar_state: offer ISAC only where it runs. */
        onState(d) {
            const modes = Array.isArray(d.isac_modes) ? d.isac_modes : null;
            available = Boolean(modes);
            modRow.hidden = !available;
            tabBtn.dataset.mode = available ? 'fmcw' : 'isac';
            tabBtn.hidden = !available || !document.querySelector('.mode-tabs[data-mode="fmcw"]');
            if (available && modSel.options.length !== modes.length) {
                const keep = d.running ? (d.cfg?.isac || 'off') : (modSel.value || 'off');
                modSel.innerHTML = '';
                modes.forEach((m) => modSel.add(new Option(MOD_LABELS[m] || m, m)));
                modSel.value = modes.includes(keep) ? keep : 'off';
            }
            gate();
        },

        /** What Start sends: nothing at all where ISAC is not offered. */
        params() {
            if (!available) return {};
            const r = parseFloat(rangeIn.value);
            return { isac: modSel.value || 'off', isac_range: Number.isFinite(r) && r >= 0 ? r : null };
        },

        gate,

        onFrame(frame) {
            if (!available) return;
            const f = frame?.isac;
            note.hidden = Boolean(f);
            if (!f) {
                Object.values(fields).forEach((s) => { s.textContent = '--'; });
                window.Plotly.restyle(chartId, { x: [[]], y: [[]] }, [1]);
                return;
            }
            const pts = f.constellation || [];
            window.Plotly.restyle(chartId, { x: [pts.map((p) => p[0])], y: [pts.map((p) => p[1])] }, [1]);
            fields.ber.textContent = f.ber == null ? '--' : f.ber === 0 ? '0' : f.ber.toExponential(1);
            fields.errors.textContent = f.bit_errors == null ? '--' : `${f.bit_errors} / ${f.bits_per_burst}`;
            fields.evm.textContent = fmt(f.evm_db, 1, ' dB');
            fields.rate.textContent = fmt(f.rate_bps / 1e3, 2, ' kbps');
            fields.range.textContent = fmt(f.range, 2, ' m');
            fields.offset.textContent = `${f.offset} chirps`;
            fields.lock.textContent = f.lock_ratio >= 1e6 ? 'clean' : `${fmt(f.lock_ratio, 1)}x`;
            fields.rotation.textContent = fmt((f.rotation * 180) / Math.PI, 1, '°/chirp');
            if (f.error) note.textContent = f.error;
            note.hidden = !f.error;
        },
    };
}
