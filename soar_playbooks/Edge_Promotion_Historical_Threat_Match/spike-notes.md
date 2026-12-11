# Spike: what the wrapper playbook needs from SOAR

Temporary; Task 8 deletes this file. Fill in the **Result** lines.

## 1. Can an ES playbook run another ES playbook as a child?

1. In ES, **Security Content → SOAR Playbooks → Create**, type **ES** (same as *Historical Threat Match Response*), name `Spike - child ES playbook`.
2. Add a **Playbook** block after start and pick *local/Historical Threat Match Response*.
   **If it is not in the block's list, stop: SOAR does not run an ES playbook as a child.**
   Name the block `atc`; after it, add a code block `atc_done` with `phantom.debug("atc_done: %s" % kwargs)`.
3. Attach it instead of *Historical Threat Match Response* in a test automation rule on *Threat - Threat List Activity - Rule*, and trigger a historical match.

**Pass:** the TimeCapsule playbook is offered in the Playbook block, runs on the same finding to the end (investigation and its notes exist), and `atc_done` is logged.

**Result:** 2026-12-11: *Historical Threat Match Response* is offered in the Playbook block's picker. Run on a finding not yet confirmed.

## 2. Polling loop code

In the same playbook, add an action block **get job** (Data Promotion asset), enable **Loop**: delay 60 s, at most 90 iterations, exit when `action_result.data.*.is_final == true`. Save, then export the playbook (or open it in the Python editor).

**Result:** paste the generated code of that block and its callback here.

## 3. The investigation's ID after the child finishes

In `atc_done`, try these and log what each returns:

```python
phantom.debug(phantom.collect2(container=container, datapath=["start_investigations_2:action_result.data.*.id"]))
phantom.debug(phantom.collect2(container=container, datapath=["finding:consolidated_findings.investigation_id"]))
phantom.debug(container)
```

**Result:** which one gives the investigation ID (the `id` that **add finding or investigation note** takes)?
