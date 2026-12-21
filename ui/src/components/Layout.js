/**
 * Layout primitives. Spacing comes from @splunk/themes variables only, so the page
 * follows the active Splunk theme (light / dark, enterprise / prisma) without any
 * hard-coded colors or sizes.
 */
import React from 'react';
import ControlGroup from '@splunk/react-ui/ControlGroup';
import styled from 'styled-components';
import { variables } from '@splunk/themes';

export const Page = styled.div`
    display: flex;
    flex-direction: column;
    gap: ${variables.spacingLarge};
    padding: ${variables.spacingLarge} ${variables.spacingXLarge};
`;

export const Stack = styled.div`
    display: flex;
    flex-direction: column;
    gap: ${(p) => (p.$gap === 'small' ? variables.spacingSmall : variables.spacingMedium)};
`;

export const Row = styled.div`
    display: flex;
    flex-wrap: wrap;
    align-items: ${(p) => p.$align || 'flex-start'};
    justify-content: ${(p) => p.$justify || 'flex-start'};
    gap: ${variables.spacingMedium};
`;

/** A form field that grows to fill the row and wraps on narrow screens. */
export const Field = styled.div`
    flex: ${(p) => p.$flex || '1 1 260px'};
    min-width: 0;
`;

/** A button next to fields whose labels sit on top: the same label / control / help
 * structure as theirs, with an empty label and help, so the boxes line up exactly. */
export const ButtonSlot = ({ children }) => (
    <ControlGroup label={'\u00a0'} labelPosition="top" help={'\u00a0'}>
        {children}
    </ControlGroup>
);

/** SidePanel inner element: a full-height column, so the body below the header can scroll. */
export const SIDE_PANEL_INNER = { display: 'flex', flexDirection: 'column', width: 600, maxWidth: '100vw' };

/** Fixed header of a side panel (title and Close); stays visible while the body scrolls. */
export const SidePanelHeader = styled.div`
    flex: 0 0 auto;
    padding: ${variables.spacingLarge} ${variables.spacingXLarge} ${variables.spacingSmall};
    border-bottom: 1px solid ${variables.borderColorWeak};
`;

/** Scrolling body of a side panel (the SUIT SidePanel pattern: flex 1 0 0px + overflow auto). */
export const SidePanelBody = styled.div`
    flex: 1 0 0px;
    min-height: 0;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: ${variables.spacingLarge};
    padding: ${variables.spacingLarge} ${variables.spacingXLarge} ${variables.spacingXLarge};
    box-sizing: border-box;

    /* Children keep their natural height and the body scrolls. Without this, a child with
       overflow: hidden (e.g. DefinitionList) shrinks to fit and its content spills under
       whatever follows it. */
    & > * {
        flex-shrink: 0;
    }
`;

/** Keeps numbers like "1,234 of 5,678" on one line in narrow table cells. */
export const Nowrap = styled.span`
    white-space: nowrap;
`;
