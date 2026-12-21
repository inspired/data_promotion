import React, { useEffect, useState } from 'react';
import Link from '@splunk/react-ui/Link';
import Message from '@splunk/react-ui/Message';
import P from '@splunk/react-ui/Paragraph';
import Table from '@splunk/react-ui/Table';
import Typography from '@splunk/react-ui/Typography';
import WaitSpinner from '@splunk/react-ui/WaitSpinner';
import styled from 'styled-components';
import { fetchFieldSamples } from '../lib/api';
import { formatCount, formatPresence, mergeFieldSamples } from '../lib/promotion';
import { Stack } from './Layout';

const SHOWN = 50;

// The mono font draws "[]" as a ligature (a box); paths need the characters as typed.
const NoLigatures = styled.span`
    font-variant-ligatures: none;
    font-feature-settings: 'liga' 0, 'calt' 0;
`;

// Samples change at most once per catalog run: fetch each sourcetype once per page load.
const cache = new Map();

function useSample(sourcetype) {
    const [state, setState] = useState(() => cache.get(sourcetype) || { loading: true });
    useEffect(() => {
        if (cache.has(sourcetype)) return undefined;
        let live = true;
        fetchFieldSamples(sourcetype)
            .then((rows) => {
                const s = { sample: mergeFieldSamples(rows) };
                cache.set(sourcetype, s);
                if (live) setState(s);
            })
            .catch((e) => { if (live) setState({ error: e.message || String(e) }); });
        return () => { live = false; };
    }, [sourcetype]);
    return state;
}

const ago = (epoch) => {
    const s = Math.floor(Date.now() / 1000) - Number(epoch || 0);
    if (!epoch || s < 0) return '';
    if (s < 120) return ' · just now';
    if (s < 7200) return ` · ${Math.floor(s / 60)} min ago`;
    if (s < 172800) return ` · ${Math.floor(s / 3600)} h ago`;
    return ` · ${Math.floor(s / 86400)} days ago`;
};

function IndexedFields({ fields }) {
    return (
        <P>
            <Typography as="span" color="muted">Indexed fields: </Typography>
            {fields.length ? fields.map((f) => f.name).join(', ') : 'none'}
        </P>
    );
}

/** What one sourcetype's events contain, from the forwarders' samples: field paths, types, presence. */
export default function SchemaSample({ sourcetype }) {
    const { loading, error, sample } = useSample(sourcetype);
    const [all, setAll] = useState(false);

    if (loading) return <WaitSpinner size="medium" />;
    if (error) return <Message type="error">{`Could not load the field sample: ${error}`}</Message>;
    if (!sample) return <P>No forwarder has sampled this sourcetype yet.</P>;

    const header = `Sampled ${formatCount(sample.events)} events from ${formatCount(sample.agents)} forwarder${sample.agents === 1 ? '' : 's'}${ago(sample.sampledAt)}`;
    if (!sample.schemaAgents) {
        return (
            <Stack $gap="small">
                <Typography as="p" color="muted">{header}</Typography>
                <P>This forwarder&apos;s agent is too old to sample fields (needs 3.0.0).</P>
                <IndexedFields fields={sample.fields} />
            </Stack>
        );
    }
    const total = sample.jsonEvents + sample.rawEvents;
    const rows = all ? sample.schema : sample.schema.slice(0, SHOWN);
    return (
        <Stack $gap="small">
            <Typography as="p" color="muted">{header}</Typography>
            {sample.jsonEvents === 0 ? (
                <P>Events are raw text; no JSON fields to show.</P>
            ) : (
                <>
                    {sample.rawEvents > 0 && (
                        <P>{`${formatCount(sample.rawEvents)} of ${formatCount(total)} sampled events are raw text, not JSON.`}</P>
                    )}
                    <Table>
                        <Table.Head>
                            <Table.HeadCell>Field</Table.HeadCell>
                            <Table.HeadCell>Type</Table.HeadCell>
                            <Table.HeadCell align="right">Present</Table.HeadCell>
                        </Table.Head>
                        <Table.Body>
                            {rows.map((r) => (
                                <Table.Row key={r.path}>
                                    <Table.Cell>
                                        <NoLigatures><Typography as="span" variant="monoSmallBody">{r.path}</Typography></NoLigatures>
                                        {r.truncated && <Typography as="span" color="muted"> (not expanded)</Typography>}
                                    </Table.Cell>
                                    <Table.Cell>{r.types.join(' | ')}</Table.Cell>
                                    <Table.Cell align="right">{formatPresence(r.count, sample.jsonEvents)}</Table.Cell>
                                </Table.Row>
                            ))}
                        </Table.Body>
                    </Table>
                    {!all && sample.schema.length > SHOWN && (
                        <Link to="#" onClick={(e) => { e.preventDefault(); setAll(true); }}>
                            {`Show all ${formatCount(sample.schema.length)} fields`}
                        </Link>
                    )}
                    {sample.schemaTruncated && (
                        <Typography as="p" color="muted">Only the first 500 fields are shown; the sample has more.</Typography>
                    )}
                </>
            )}
            <IndexedFields fields={sample.fields} />
        </Stack>
    );
}
