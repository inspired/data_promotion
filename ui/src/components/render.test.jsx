/**
 * @jest-environment jsdom
 */
import React from 'react';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import SplunkThemeProvider from '@splunk/themes/SplunkThemeProvider';
import { ForwardersTable, SourcetypesTable } from './Catalog';
import NewPromotion from './NewPromotion';
import JobPanel from './JobPanel';
import JobsTable from './JobsTable';
import PromotionPlanner from './PromotionPlanner';
import AgentView from './AgentView';
import { fetchForwarderCatalog, fetchFieldSamples, fetchSizeEstimate, submitPromotion } from '../lib/api';
import { IndexFilterField, LongRangeNotice } from './NewPromotion';

// SplunkwebConnector talks to splunkd (time parsing, capabilities); pass children through.
jest.mock('@splunk/react-time-range/SplunkwebConnector', () => ({
    __esModule: true,
    default: ({ children }) => {
        const React = require('react'); // eslint-disable-line global-require
        const presets = require('@splunk/react-time-range/presets').default; // eslint-disable-line global-require
        return React.cloneElement(children, { presets });
    },
}));

jest.mock('../lib/api', () => ({
    verifyJob: jest.fn(() => Promise.resolve({ items: [], events: 0 })),
    submitPromotion: jest.fn(() => Promise.resolve({
        job: { job_id: 'new1', status: 'pending', earliest: 1795132800, latest: 1795219200 }, warnings: [],
    })),
    fetchForwarderCatalog: jest.fn(() => Promise.resolve([])),
    fetchSizeEstimate: jest.fn(() => Promise.resolve({ forwarders: 0, bytes: 0, largest: null, over_limit: [] })),
    fetchFieldSamples: jest.fn(() => Promise.resolve([
        { agent: 'a1', indexes: ['_internal', 'main'], indexed_fields: ['node_guid'], events_sampled: 200, sampled_at: 1 },
        { agent: 'a2', indexes: ['_internal'], indexed_fields: [], events_sampled: 200, sampled_at: 2 },
    ])),
    cancelJob: jest.fn(() => Promise.resolve({})),
    fetchTasks: jest.fn(() => Promise.resolve([
        { _key: 't1', agent_host: 'hf-osl-0001', status: 'done', files_done: 3, files_total: 3, events_staged: 1000, message: 'ok' },
        { _key: 't2', agent_host: 'hf-ams-0002', status: 'failed', files_done: 0, files_total: 2, events_staged: 0, message: 'disk full' },
    ])),
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const job = {
    _key: '20261123-142538-99255a',
    job_id: '20261123-142538-99255a',
    status: 'completed',
    forwarders: '5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8',
    sourcetype: 'splunkd',
    index_filter: '*',
    earliest: 1795042800,
    latest: 1795179600,
    files_total: 7,
    files_done: 7,
    bytes_read: 283505189,
    events_staged: 844426,
    events_indexed: 844426,
    submitted_at: 1795439138,
    submitted_by: 'admin',
    started_at: 1795439140,
    finished_at: 1795439182,
    completed_at: 1795439300,
    agents_expected: 2,
    agents_reported: 2,
    message: '844426 of 844426 events indexed',
};

const mounted = [];

async function render(el) {
    const div = document.createElement('div');
    document.body.appendChild(div);
    const root = createRoot(div);
    mounted.push({ root, div });
    await act(async () => {
        root.render(<SplunkThemeProvider family="enterprise" colorScheme="light">{el}</SplunkThemeProvider>);
    });
    return { root, text: () => document.body.textContent };
}

// Unmount instead of wiping document.body: react-ui keeps a shared layer container
// (used by SidePanel / Modal portals) attached to the body across renders.
afterEach(async () => {
    while (mounted.length) {
        const { root, div } = mounted.pop();
        await act(async () => root.unmount()); // eslint-disable-line no-await-in-loop
        div.remove();
    }
});

test('JobsTable renders a job row', async () => {
    const { text } = await render(<JobsTable jobs={[job, { ...job, _key: 'b', job_id: 'b', status: 'running' }]} onSelect={() => {}} />);
    expect(text()).toContain('20261123-142538-99255a');
    expect(text()).toContain('Completed');
    expect(text()).toContain('Running');
    expect(text()).toContain('844,426 of 844,426 events indexed');
});

test('JobsTable empty state', async () => {
    const { text } = await render(<JobsTable jobs={[]} onSelect={() => {}} />);
    expect(text()).toContain('No promotion jobs yet');
});

const stRows = (st, n = 1) => Array.from({ length: n }, (_, i) => ({
    _key: `${st}|2026-11-1${i}`, sourcetype: st, day: `2026-11-1${i}`, files: 7, bytes: 283505189,
    earliest: 1795068000, latest: 1795093200, forwarders: 2, updated_at: 1,
}));
const stFwd = (st) => [{ guid: 'G1', sourcetypes: [st] }, { guid: 'G2', sourcetypes: [st] }, { guid: 'G3', sourcetypes: ['other'] }];
const schemaRow = (agent, paths, extra = {}) => ({
    agent, indexes: ['main'], indexed_fields: ['node_guid'], events_sampled: 200, json_events: 200, raw_events: 0,
    sampled_at: 1, schema: JSON.stringify(paths), ...extra,
});

async function expandFirst() {
    const toggle = document.querySelector('td[data-test="expand"] button');
    await act(async () => { toggle.click(); });
    await act(async () => { await Promise.resolve(); });
}

test('SourcetypesTable renders one row per sourcetype', async () => {
    const { text } = await render(
        <SourcetypesTable onPick={() => {}} forwarders={stFwd('splunkd')} rows={[...stRows('splunkd', 2), ...stRows('access')]} />
    );
    expect(text()).toContain('2 sourcetypes');
    expect(text()).toContain('540.7 MB');
    expect(text()).not.toContain('Day (UTC)');
    const row = [...document.querySelectorAll('tbody tr')].find((tr) => tr.textContent.includes('splunkd'));
    expect(row.textContent).toContain('2'); // forwarders holding splunkd
});

test('clicking the sourcetype opens the planner', async () => {
    const onPick = jest.fn();
    await render(<SourcetypesTable onPick={onPick} forwarders={stFwd('pick')} rows={stRows('pick')} />);
    const link = [...document.querySelectorAll('a')].find((a) => a.textContent === 'pick');
    await act(async () => { link.click(); });
    expect(onPick).toHaveBeenCalledWith('pick');
});

test('expanding a sourcetype shows its schema', async () => {
    const paths = [{ path: 'user.name', types: ['string'], count: 200 }, { path: 'deep', types: ['object'], count: 100, truncated: true }];
    fetchFieldSamples.mockResolvedValueOnce([schemaRow('a1', paths), schemaRow('a2', paths)]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('json1')} rows={stRows('json1')} />);
    await expandFirst();
    expect(fetchFieldSamples).toHaveBeenCalledWith('json1');
    expect(text()).toContain('user.name');
    expect(text()).toContain('400 / 400 · 100 %');
    expect(text()).toContain('200 / 400 · 50 %');
    expect(text()).toContain('(not expanded)');
    expect(text()).toContain('Sampled 400 events from 2 forwarders');
    expect(text()).toContain('node_guid');
});

test('raw-text sourcetype', async () => {
    fetchFieldSamples.mockResolvedValueOnce([schemaRow('a1', [], { json_events: 0, raw_events: 200 })]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('raw1')} rows={stRows('raw1')} />);
    await expandFirst();
    expect(text()).toContain('Events are raw text; no JSON fields to show.');
    expect(text()).toContain('node_guid');
});

test('mixed raw and JSON events', async () => {
    fetchFieldSamples.mockResolvedValueOnce([schemaRow('a1', [{ path: 'a', types: ['string'], count: 80 }], { json_events: 80, raw_events: 120 })]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('mix1')} rows={stRows('mix1')} />);
    await expandFirst();
    expect(text()).toContain('120 of 200 sampled events are raw text, not JSON.');
    expect(text()).toContain('80 / 80 · 100 %');
});

test('unreadable schema', async () => {
    fetchFieldSamples.mockResolvedValueOnce([{ agent: 'a1', indexes: ['main'], indexed_fields: ['node_guid'], events_sampled: 200, sampled_at: 1, schema: '{oops' }]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('bad1')} rows={stRows('bad1')} />);
    await expandFirst();
    expect(text()).toContain('The field sample could not be read.');
    expect(text()).not.toContain('too old');
    expect(text()).toContain('node_guid');
});

test('nothing sampled yet', async () => {
    fetchFieldSamples.mockResolvedValueOnce([]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('none1')} rows={stRows('none1')} />);
    await expandFirst();
    expect(text()).toContain('No forwarder has sampled this sourcetype yet.');
});

test('more than 50 fields', async () => {
    const paths = Array.from({ length: 60 }, (_, i) => ({ path: `f${String(i).padStart(2, '0')}`, types: ['string'], count: 200 - i }));
    fetchFieldSamples.mockResolvedValueOnce([schemaRow('a1', paths, { schema_truncated: true })]);
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('wide1')} rows={stRows('wide1')} />);
    await expandFirst();
    expect(text()).toContain('f49');
    expect(text()).not.toContain('f50');
    expect(text()).toContain('Only the first 500 fields are shown; the sample has more.');
    const more = [...document.querySelectorAll('a, button')].find((b) => b.textContent === 'Show all 60 fields');
    await act(async () => { more.click(); });
    expect(text()).toContain('f59');
});

test('fetch error shows inline', async () => {
    fetchFieldSamples.mockRejectedValueOnce(new Error('HTTP 500'));
    const { text } = await render(<SourcetypesTable onPick={() => {}} forwarders={stFwd('err1')} rows={stRows('err1')} />);
    await expandFirst();
    expect(text()).toContain('HTTP 500');
});

test('JobPanel shows details and actions', async () => {
    const { text } = await render(<JobPanel job={{ ...job, status: 'running' }} onClose={() => {}} onChanged={() => {}} />);
    expect(text()).toContain('Events promoted');
    expect(text()).toContain('2 of 2 forwarders reported');
    expect(text()).toContain('Progress per forwarder');
    expect(text()).toContain('disk full');
    expect(text()).toContain('Cancel job');
    expect(text()).toContain('Promote again');
    expect(text()).toContain('Count now');
});

const G = '5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8';
const slices = [
    { forwarder: G, index: '_internal', earliest: 1795042800, latest: 1795046400 },
    { forwarder: G, index: 'main', earliest: 1795050000, latest: 1795053600 },
];

test('JobPanel lists the selection', async () => {
    const { text } = await render(<JobPanel job={{ ...job, select: JSON.stringify(slices), select_count: 2 }}
        nameByGuid={{ [G]: 'hf-osl-0001' }} onClose={() => {}} onChanged={() => {}} />);
    expect(text()).toContain('Selection');
    expect(text()).toContain('2 slices');
    expect(text()).toContain('hf-osl-0001 · main · 2026-11-19 01:00:00 → 2026-11-19 02:00:00 UTC');
});

test('JobPanel: a selection that does not parse shows its count', async () => {
    const { text } = await render(<JobPanel job={{ ...job, select: '{oops', select_count: 3 }}
        onClose={() => {}} onChanged={() => {}} />);
    expect(text()).toContain('3 slices');
});

test('JobPanel without a selection shows no Selection row', async () => {
    const { text } = await render(<JobPanel job={job} onClose={() => {}} onChanged={() => {}} />);
    expect(text()).not.toContain('Selection');
});

test('JobPanel: Promote again resends the selection', async () => {
    submitPromotion.mockClear();
    await render(<JobPanel job={{ ...job, select: JSON.stringify(slices), select_count: 2 }}
        onClose={() => {}} onChanged={() => {}} />);
    const open = [...document.querySelectorAll('button')].find((b) => b.textContent === 'Promote again');
    await act(async () => { open.click(); });
    const buttons = [...document.querySelectorAll('button')].filter((b) => b.textContent === 'Promote again');
    await act(async () => { buttons[buttons.length - 1].click(); });
    expect(submitPromotion).toHaveBeenCalledWith({ sourcetype: 'splunkd', targetIndex: undefined, select: slices });
});

test('JobPanel cancel opens a confirm dialog', async () => {
    const { text } = await render(<JobPanel job={{ ...job, status: 'pending' }} onClose={() => {}} onChanged={() => {}} />);
    const btn = [...document.querySelectorAll('button')].find((b) => b.textContent === 'Cancel job');
    await act(async () => { btn.click(); });
    expect(text()).toContain('Cancel this promotion?');
    expect(text()).toContain('The job has not started and will not run.');
});

test('JobPanel hides cancel for finished jobs', async () => {
    const { text } = await render(<JobPanel job={job} onClose={() => {}} onChanged={() => {}} />);
    expect(text()).not.toContain('Cancel job');
    expect(text()).toContain('844426 of 844426 events indexed');
});

const fwd = [
    { guid: '5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8', hostname: 'splunk1', label: 'splunk1', status: 'stale', version: '1.2.1', sourcetypes: ['splunkd'], files: 7, bytes: 283505189, days: 1, earliest: 1795068000, latest: 1795093200, last_seen: null },
];

test('ForwardersTable flags missing decompressor', async () => {
    const { text } = await render(<ForwardersTable forwarders={[{ ...fwd[0], decompress_missing: ['zstd'] }]} />);
    expect(text()).toContain('zstd missing');
});

test('AgentView shows missing decompressor', async () => {
    fetchForwarderCatalog.mockResolvedValueOnce([]);
    const forwarder = { ...fwd[0], agents: [fwd[0].guid], decompress_missing: ['zstd', 'lz4'] };
    const { text } = await render(
        <AgentView forwarder={forwarder} jobs={[]} onClose={() => {}} onSubmitted={() => {}} onOpenJob={() => {}} />
    );
    expect(text()).toContain('zstd is not installed on this forwarder; its .zst files cannot be sampled or promoted. Install zstd or set zstd_command.');
    expect(text()).toContain('lz4 is not installed on this forwarder; its .lz4 files cannot be sampled or promoted. Install lz4 or set lz4_command.');
});

test('ForwardersTable renders forwarders', async () => {
    const { text } = await render(<ForwardersTable forwarders={fwd} />);
    expect(text()).toContain('splunk1');
    expect(text()).toContain('5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8');
    expect(text()).toContain('1 forwarder · 1 not reporting · times in UTC');
    expect(text()).toContain('Not reporting');
    expect(text()).toContain('1.2.1');
});

test('JobPanel lists forwarder names', async () => {
    const { text } = await render(<JobPanel job={job} nameByGuid={{ '5A8D3399-FD7B-41CB-B0A9-23CC0BCE0EF8': 'splunk1' }} onClose={() => {}} onChanged={() => {}} />);
    expect(text()).toContain('splunk1');
});

test('JobsTable paginates', async () => {
    const many = Array.from({ length: 30 }, (_, i) => ({ ...job, _key: `k${i}`, job_id: `job-${i}`, submitted_at: i }));
    const { text } = await render(<JobsTable jobs={many} onSelect={() => {}} />);
    expect(text()).toContain('job-0');
    expect(text()).not.toContain('job-29');
});

test('NewPromotion form rows share two columns', async () => {
    await render(<NewPromotion catalog={[]} forwarders={fwd} onSubmitted={() => {}} />);
    const rows = [...document.querySelectorAll('[data-test="form-row"]')];
    expect(rows).toHaveLength(2);
    rows.forEach((r) => expect(r.children).toHaveLength(2));
    // The right column starts with Time range above and Index filter below, so they line up.
    expect(rows[0].children[1].textContent).toMatch(/^Time range/);
    expect(rows[1].children[1].textContent).toMatch(/^Index filter/);
    // Promote sits in a labelled slot like the fields, so its box lines up with theirs.
    const promote = [...rows[1].querySelectorAll('button')].find((b) => b.textContent === 'Promote');
    expect(promote.closest('[data-test="control-group"]')).not.toBeNull();
});

test('NewPromotion renders the form', async () => {
    const { text } = await render(<NewPromotion catalog={[{ sourcetype: 'splunkd', days: 1, files: 7, bytes: 1, firstDay: '2026-11-19', lastDay: '2026-11-19' }]} forwarders={fwd} onSubmitted={() => {}} />);
    expect(text()).toContain('Forwarders');
    expect(text()).toContain('Pick a sourcetype first.');
});

const catalogRows = [
    { sourcetype: 'splunkd', day: '2026-11-19', files: 24, bytes: 1e9, earliest: 1795046400, latest: 1795129200, forwarders: 2 },
    { sourcetype: 'splunkd', day: '2026-11-20', files: 12, bytes: 5e8, earliest: 1795132800, latest: 1795176000, forwarders: 2 },
];

test('PromotionPlanner shows data, earlier promotions and the preselected day', async () => {
    const { text } = await render(
        <PromotionPlanner
            sourcetype="splunkd"
            initialDay="2026-11-19"
            catalogRows={catalogRows}
            jobs={[job]}
            forwarders={fwd}
            onClose={() => {}}
            onSubmitted={() => {}}
            onOpenJob={() => {}}
        />
    );
    expect(text()).toContain('Promote splunkd');
    expect(document.body.innerHTML).toContain('2026-11-19 00:00');
    expect(text()).toContain('24 hours');
    // The completed job (2026-11-19 23:00 → 2026-11-21 09:00) overlaps that day.
    expect(text()).toContain('overlaps 1 earlier promotion');
    expect(document.querySelectorAll('[data-job]').length).toBe(1);
});

test('Status is a colored icon with text, not a badge; tables have no row stripes', async () => {
    await render(<JobsTable jobs={[job, { ...job, _key: 'f', job_id: 'f', status: 'failed' }]} onSelect={() => {}} />);
    expect(document.querySelector('[data-test="badge"]')).toBeNull();
    const tones = [...document.querySelectorAll('[data-status-tone]')].map((el) => [el.textContent, el.dataset.statusTone]);
    expect(tones).toEqual([['Completed', 'positive'], ['Failed', 'negative']]);
    expect(document.querySelectorAll('[data-status-tone] svg').length).toBe(2);
});

test('JobPanel: Open in Search for a completed job, with its destination index', async () => {
    await render(<JobPanel job={{ ...job, target_index: 'promotion_test' }} onClose={() => {}} onChanged={() => {}} />);
    const link = [...document.querySelectorAll('a')].find((a) => a.textContent.startsWith('Open in Search'));
    expect(link).toBeTruthy();
    const url = new URL(link.getAttribute('href'), 'http://x');
    expect(url.pathname).toMatch(/\/app\/search\/search$/);
    expect(url.searchParams.get('q')).toBe('search index=promotion_test promote_job="20261123-142538-99255a"');
    expect(url.searchParams.get('earliest')).toBe('1795042800');
    expect(link.getAttribute('target')).toBe('_blank');
    expect(document.body.textContent).toContain('promotion_test');
});

test('JobPanel: no Open in Search while running', async () => {
    await render(<JobPanel job={{ ...job, status: 'running' }} onClose={() => {}} onChanged={() => {}} />);
    expect(document.body.textContent).not.toContain('Open in Search');
});

function typeInto(input, value) {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(input, value);
    input.dispatchEvent(new Event('input', { bubbles: true }));
}

test('NewPromotion: destination index shows the notice and is validated', async () => {
    const { text } = await render(<NewPromotion catalog={[]} forwarders={fwd} onSubmitted={() => {}} />);
    expect(text()).toContain('Destination index');
    const input = document.querySelector('input[placeholder="Original index"]');
    await act(async () => typeInto(input, 'promotion_test'));
    expect(text()).toContain('must already exist on the indexers');
    await act(async () => typeInto(input, 'Bad Index'));
    expect(text()).not.toContain('must already exist on the indexers');
    expect(text()).toContain('Use lowercase letters');
});

test('LongRangeNotice warns for a long range to the original index', async () => {
    const { text } = await render(<LongRangeNotice seconds={30 * 86400} targetIndex="" />);
    expect(text()).toContain('about 30 days');
    expect(text()).toContain('destination index used only for promotions');
});

test('LongRangeNotice is silent with a destination index', async () => {
    const { text } = await render(<LongRangeNotice seconds={30 * 86400} targetIndex="promoted" />);
    expect(text()).not.toContain('about 30 days');
});

test('NewPromotion: no long-range warning for the default 24 hours', async () => {
    const { text } = await render(<NewPromotion catalog={[]} forwarders={fwd} onSubmitted={() => {}} />);
    expect(text()).not.toContain('buckets then span weeks');
});

const GIB = 1024 ** 3;
// API estimate (GET estimate) from [guid, name, GiB, limit GiB or null for the default].
const estimateSummary = (rows) => {
    const per = rows.map(([guid, name, gib, limitGib]) => ({
        guid, name, bytes: gib * GIB, limit: (limitGib || 50) * GIB,
    })).sort((a, b) => b.bytes - a.bytes);
    return {
        forwarders: per.length,
        bytes: per.reduce((t, r) => t + r.bytes, 0),
        seconds: 172800,
        largest: per[0] || null,
        over_limit: per.filter((r) => r.bytes > r.limit),
        per_forwarder: per,
    };
};

async function plannerWithEstimate(rows) {
    jest.useFakeTimers();
    fetchSizeEstimate.mockClear();
    fetchSizeEstimate.mockImplementation(() => Promise.resolve(estimateSummary(rows)));
    try {
        const r = await render(
            <PromotionPlanner sourcetype="splunkd" initialDay="2026-11-19" catalogRows={catalogRows} jobs={[]}
                forwarders={fwd} onClose={() => {}} onSubmitted={() => {}} onOpenJob={() => {}} />
        );
        await act(async () => { jest.advanceTimersByTime(1000); });
        return r;
    } finally {
        jest.useRealTimers();
    }
}

test('PromotionPlanner shows the estimated size of the selection', async () => {
    const { text } = await plannerWithEstimate([['A1', 'hf-osl-0001', 30, 50], ['A2', 'hf-ams-0002', 10, 50]]);
    expect(fetchSizeEstimate).toHaveBeenCalledWith('splunkd', [], 1795046400, 1795132800);
    expect(text()).toContain('about 40.0 GB from 2 forwarders, at most 30.0 GB from one forwarder (hf-osl-0001)');
    expect(text()).not.toContain('promote nothing');
});

test('PromotionPlanner warns about forwarders over their limit, by name', async () => {
    const { text } = await plannerWithEstimate([
        ['A1', 'hf-osl-0001', 72, 50], ['A2', 'hf-ams-0002', 60, null], ['A3', 'hf-fra-0003', 10, 50],
    ]);
    expect(text()).toContain('2 of 3 forwarders would read more than their limit and promote nothing');
    expect(text()).toContain('hf-osl-0001 (72.0 GB, limit 50.0 GB)');
    expect(text()).toContain('hf-ams-0002 (60.0 GB, limit 50.0 GB)');
    expect(text()).toContain('The other forwarders still promote their share.');
});

test('IndexFilterField suggests the sampled indexes of the sourcetype', async () => {
    const { text } = await render(<IndexFilterField sourcetype="splunkd" value="*" onChange={() => {}} />);
    expect(fetchFieldSamples).toHaveBeenCalledWith('splunkd');
    expect(text()).toContain('2 indexes seen in sampled events.');
});

test('IndexFilterField keeps working without a sample', async () => {
    fetchFieldSamples.mockResolvedValueOnce([]);
    const { text } = await render(<IndexFilterField sourcetype="syslog" value="ma*" onChange={() => {}} />);
    expect(text()).toContain('Wildcards allowed');
    expect(text()).not.toContain('seen in sampled events');
});

test('AgentView lists the agent datasets and promotes from that agent only', async () => {
    fetchForwarderCatalog.mockResolvedValueOnce([
        ...catalogRows.map((r) => ({ ...r, agent: fwd[0].guid })),
        { sourcetype: 'syslog', day: '2026-11-20', files: 3, bytes: 3e6, earliest: 1795132800, latest: 1795140000, agent: fwd[0].guid },
    ]);
    const onSubmitted = jest.fn();
    const forwarder = { ...fwd[0], agents: [fwd[0].guid], sourcetypes: ['splunkd', 'syslog'] };
    const { text } = await render(
        <AgentView forwarder={forwarder} jobs={[job]} onClose={() => {}} onSubmitted={onSubmitted} onOpenJob={() => {}} />
    );
    expect(fetchForwarderCatalog).toHaveBeenCalledWith(fwd[0].guid);
    expect(text()).toContain('2 datasets');
    expect(text()).toContain('splunkd on splunk1');
    expect(text()).not.toContain('Forwarders'); // no forwarder picker: fixed to this forwarder
    const syslogRow = [...document.querySelectorAll('tr')].find((tr) => tr.textContent.startsWith('syslog'));
    await act(async () => syslogRow.click());
    expect(text()).toContain('syslog on splunk1');

    const start = document.querySelector('input[placeholder="YYYY-MM-DD HH:MM"]');
    await act(async () => typeInto(start, '2026-11-20 00:00'));
    await act(async () => start.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
    const btn = [...document.querySelectorAll('button')].find((b) => b.textContent === 'Promote from splunk1');
    await act(async () => btn.click());
    expect(submitPromotion).toHaveBeenCalledWith(expect.objectContaining({
        sourcetype: 'syslog', forwarders: [fwd[0].guid], targetIndex: '', earliest: 1795132800, latest: 1795219200,
    }));
    expect(onSubmitted).toHaveBeenCalledWith('new1');
});
