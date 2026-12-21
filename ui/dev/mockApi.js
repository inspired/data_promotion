// Mock data for the visual harness (dev only): many agents and forwarders, jobs in every state.
const G = (i) => `${String(i).padStart(8, '0')}-AAAA-4BBB-8CCC-${String(i).padStart(12, '0')}`;
const now = Math.floor(Date.now() / 1000);
const sts = ['splunkd', 'syslog', 'aws:cloudtrail', 'pan:traffic', 'WinEventLog'];
const host = (i) => `hf-${['fra', 'ams', 'osl', 'iad'][i % 4]}-${String(i).padStart(4, '0')}.corp.example`;
const N = 1500;
const toEpoch = (v) => {
    const t = String(v);
    if (/^\d+(\.\d+)?$/.test(t)) return Number(t);
    const m = /^-(\d+)(d|h)/.exec(t);
    return m ? now - Number(m[1]) * (m[2] === 'd' ? 86400 : 3600) : now;
};

export const fetchCatalog = async () => sts.flatMap((st, i) => [0, 1, 2].map((d) => ({
    sourcetype: st, day: `2026-11-${19 + d}`, files: String(24 * (40 + i * 30)), bytes: String(2.1e10 * (i + 1)),
    earliest: String(1795046400 + d * 86400), latest: String(1795132800 + d * 86400),
    forwarders: String(300 * (i + 1)), agents: String(300 * (i + 1)), updated_at: String(now - 240),
})));
// Every forwarder promotes its own files (GET forwarders rows).
export const fetchForwarders = async () => Array.from({ length: N }, (_, i) => ({
    guid: G(i), agents: [G(i)], hostname: host(i), label: host(i), sourcetypes: sts.slice(0, 1 + (i % 5)),
    days: 3, files: 72, bytes: 1.4e9 + i * 1e6, earliest: 1795046400, latest: 1795305600,
    status: i % 300 === 5 ? 'stale' : 'reporting', last_seen: i % 300 === 5 ? now - 7200 : now - (i % 5) * 60,
    version: '2.2.0', max_bytes_per_job: i % 50 === 0 ? 107374182400 : 53687091200,
    decompress_missing: i % 300 === 7 ? ['zstd'] : [],
})).sort((x, y) => x.label.localeCompare(y.label));
// Schema samples: cloudtrail is JSON (and hits the field cap), splunkd and syslog are raw text,
// pan:traffic mixes both, WinEventLog comes from agents too old to sample fields.
const cloudtrail = [
    ['eventVersion', ['string']], ['eventTime', ['string']], ['eventSource', ['string']], ['eventName', ['string']],
    ['awsRegion', ['string']], ['sourceIPAddress', ['string']], ['userAgent', ['string']],
    ['userIdentity', ['object']], ['userIdentity.type', ['string']], ['userIdentity.arn', ['string']],
    ['userIdentity.accountId', ['string']], ['userIdentity.sessionContext', ['object']],
    ['userIdentity.sessionContext.attributes.mfaAuthenticated', ['string']],
    ['requestParameters', ['null', 'object']], ['requestParameters.bucketName', ['string']],
    ['responseElements', ['null', 'object']], ['resources', ['array']], ['resources[].ARN', ['string']],
    ['errorCode', ['string']], ['readOnly', ['boolean']], ['eventCategory', ['string']],
    ['tlsDetails', ['object']], ['tlsDetails.tlsVersion', ['string']],
    ...Array.from({ length: 60 }, (_, k) => [`additionalEventData.key${k}`, ['string']]),
];
const schemaFor = (st, i) => {
    if (st === 'aws:cloudtrail') {
        return JSON.stringify(cloudtrail.map(([path, types], k) => ({
            path, types, count: Math.max(1, 600 - k * (k < 10 ? 2 : 9) - (i % 7)), truncated: path === 'userIdentity.sessionContext',
        })));
    }
    if (st === 'pan:traffic') return JSON.stringify([{ path: 'rule', types: ['string'], count: 200 }, { path: 'bytes', types: ['integer'], count: 190 }]);
    return '[]';
};
export const fetchFieldSamples = async (st) => Array.from({ length: 40 }, (_, i) => ({
    agent: G(i), events_sampled: 600, sampled_at: now - 300,
    indexes: st === 'splunkd' ? ['_internal', ...(i % 3 ? [] : ['_audit'])] : ['main', ...(i % 4 ? [] : [`${st.split(':')[0]}_archive`])],
    indexed_fields: i % 2 ? ['node_guid'] : [],
    ...(st === 'WinEventLog' ? {} : {
        schema: schemaFor(st, i),
        json_events: { 'aws:cloudtrail': 600, 'pan:traffic': 200 }[st] || 0,
        raw_events: { 'aws:cloudtrail': 0, 'pan:traffic': 400 }[st] ?? 600,
        schema_truncated: st === 'aws:cloudtrail',
    }),
}));
const base = { sourcetype: 'splunkd', index_filter: '*', earliest: 1795046400, latest: 1795179600, submitted_by: 'admin' };
export const fetchJobs = async () => [
    { ...base, _key: 'j1', job_id: '20261123-142538-99255a', status: 'completed', target_index: 'promotion_test', forwarders: '*', agents_expected: 1500, agents_reported: 1500, files_total: 108000, files_done: 108000, bytes_read: 2.1e12, events_staged: 844426000, events_indexed: 844426000, submitted_at: now - 4000, started_at: now - 3990, finished_at: now - 3000, completed_at: now - 2800, message: '844426000 of 844426000 events indexed' },
    { ...base, _key: 'j2', job_id: '20261123-150101-a1b2c3', status: 'running', sourcetype: 'aws:cloudtrail', forwarders: `${G(1)} ${G(2)} ${G(3)}`, agents_expected: 3, agents_reported: 3, agents_running: 1, files_total: 120, files_done: 47, bytes_read: 9.1e9, events_staged: 1203344, submitted_at: now - 300, started_at: now - 280, message: '2 of 3 forwarders finished' },
    { ...base, _key: 'j3', job_id: '20261123-150455-d4e5f6', status: 'indexing', sourcetype: 'syslog', forwarders: G(7), agents_expected: 1, agents_reported: 1, files_total: 24, files_done: 24, events_staged: 500000, events_indexed: 312000, submitted_at: now - 200, started_at: now - 190, finished_at: now - 100, message: '312000 of 500000 events indexed so far' },
    { ...base, _key: 'j4', job_id: '20261123-150700-0f0f0f', status: 'pending', sourcetype: 'pan:traffic', forwarders: '*', agents_expected: 600, submitted_at: now - 20, message: 'waiting for forwarders' },
    { ...base, _key: 'j5', job_id: '20261123-120000-bad000', status: 'failed', forwarders: G(4), agents_expected: 1, agents_reported: 1, agents_failed: 1, submitted_at: now - 9000, message: 'hf-fra-0004.corp.example: selected 61000000000 bytes exceeds max_bytes_per_job=53687091200' },
    { ...base, _key: 'j6', job_id: '20261123-110000-inc000', status: 'incomplete', forwarders: '*', agents_expected: 1500, agents_reported: 1495, agents_failed: 2, files_total: 3, files_done: 3, events_staged: 1000, events_indexed: 1000, submitted_at: now - 12000, message: '1000 of 1000 events indexed; 2 forwarder(s) failed (hf-iad-0011.corp.example: not enough free disk space (free=1073741824, min_free_bytes=10737418240)); 5 forwarder(s) did not report' },
];
export const fetchTasks = async (jobId) => (jobId.endsWith('99255a')
    // The completed job: every one of the 1,500 agents finished (72 files, ~562,951 events each).
    ? Array.from({ length: N }, (_, i) => {
        const ev = 562950 + (i % 3 === 0 ? 1 : 0);
        return {
            _key: `${jobId}|${G(i)}`, agent: G(i), agent_host: host(i), status: 'done', files_total: 72, files_done: 72,
            events_staged: ev, message: `${ev} events from 72 files handed to the stash_hec input`,
        };
    })
    : Array.from({ length: jobId.endsWith('a1b2c3') ? 3 : 45 }, (_, i) => ({
    _key: `${jobId}|${G(i)}`, agent: G(i), agent_host: host(i),
    status: i === 0 ? 'running' : i === 4 ? 'failed' : 'done', files_total: 40, files_done: i === 0 ? 7 : 40,
    events_staged: 401000 + i, message: i === 4 ? 'not enough free disk space (free=1073741824, min_free_bytes=10737418240)' : i === 0 ? 'promoting' : '401000 events from 40 files handed to the stash_hec input',
})));
export const fetchThemePreference = async () => null;
export const cancelJob = async () => ({});
export const verifyJob = async () => ({ items: [{ index: '_internal', sourcetype: 'splunkd', host: 'splunk1', count: '807600' }, { index: '_internal', sourcetype: 'splunkd', host: 'hf-fra-0004', count: '36826' }], events: 844426 });
export const submitPromotion = async ({ earliest, latest }) => ({
    job: { job_id: '20261123-160000-new000', status: 'pending', earliest: toEpoch(earliest), latest: Math.min(toEpoch(latest), now), message: 'waiting for forwarders' },
    warnings: [],
});
export const fetchForwarderCatalog = async (guid) => {
    const i = parseInt(guid.slice(0, 8), 10) || 0;
    return sts.slice(0, 1 + (i % 5)).flatMap((st, k) => [0, 1, 2].filter((d) => d !== k % 3 || k === 0).map((d) => ({
        agent: guid, sourcetype: st, day: `2026-11-${19 + d}`, files: String(24 - k * 3), bytes: String(4.6e8 / (k + 1)),
        earliest: String(1795046400 + d * 86400 + k * 3600), latest: String(1795132800 + d * 86400 - k * 7200),
        forwarders: '1', updated_at: String(now - 240),
    })));
};

// Per-forwarder size estimate, consistent with the mock catalogs above: all forwarders
// together hold the fetchCatalog bytes per day; one forwarder's view uses its
// fetchForwarderCatalog size. Every 50th forwarder reports a higher limit; older add-ons none.
// Same shape as GET estimate.
export const fetchSizeEstimate = async (sourcetype, forwarders, earliest, latest) => {
    const lo = toEpoch(earliest);
    const hi = Math.min(toEpoch(latest), now);
    const days = Math.max(0, hi - lo) / 86400;
    const pick = forwarders.length ? forwarders : Array.from({ length: N }, (_, i) => G(i));
    const perDay = forwarders.length === 1 ? 4.6e8 : (2.1e10 * (Math.max(0, sts.indexOf(sourcetype)) + 1)) / N;
    const per = pick.map((g) => {
        const i = parseInt(g.slice(0, 8), 10) || 0;
        const reported = i % 50 === 0 ? 107374182400 : (i % 3 ? 53687091200 : null);
        return {
            guid: g, name: host(i), bytes: Math.round(days * perDay * (0.7 + (i % 7) * 0.1)),
            limit: reported || 53687091200, limit_reported: !!reported,
        };
    }).filter((r) => r.bytes > 0).sort((a, b) => b.bytes - a.bytes);
    return {
        earliest: lo, latest: hi, seconds: hi - lo, forwarders: per.length,
        bytes: per.reduce((t, r) => t + r.bytes, 0), largest: per[0] || null,
        over_limit: per.filter((r) => r.bytes > r.limit), per_forwarder: per,
    };
};
