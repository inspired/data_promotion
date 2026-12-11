# Spike: what the wrapper playbook needs from SOAR

Temporary; Task 8 deletes this file. Fill in the **Result** lines.

## 1. Can an ES playbook run another ES playbook as a child?

1. In ES, **Security Content → SOAR Playbooks → Create**, type **ES** (same as *Historical Threat Match Response*), name `Spike - child ES playbook`.
2. Add a **Playbook** block after start and pick *local/Historical Threat Match Response*.
   **If it is not in the block's list, stop: SOAR does not run an ES playbook as a child.**
   Name the block `atc`; after it, add a code block `atc_done` with `phantom.debug("atc_done: %s" % kwargs)`.
3. Attach it instead of *Historical Threat Match Response* in a test automation rule on *Threat - Threat List Activity - Rule*, and trigger a historical match.

**Pass:** the TimeCapsule playbook is offered in the Playbook block, runs on the same finding to the end (investigation and its notes exist), and `atc_done` is logged.

**Result:** 2026-12-11: *Historical Threat Match Response* is offered in the Playbook block's picker. Run on a finding (container 4306): `atc_done` logged and the container lists an investigation afterwards. Pass.

## 2. Polling loop code

In the same playbook, add an action block **get job** (Data Promotion asset), enable **Loop**: delay 60 s, at most 90 iterations, exit when `action_result.data.*.is_final == true`. Save, then export the playbook (or open it in the Python editor).

**Result:** 2026-12-11, the block (the callback `loop_get_job_1` is still needed):

```python
@phantom.playbook_block()
def get_job_1(action=None, success=None, container=None, results=None, handle=None, filtered_artifacts=None, filtered_results=None, custom_function=None, loop_state_json=None, **kwargs):
    phantom.debug("get_job_1() called")
    parameters = []
    parameters.append({
        "job_id": "",
    })
    if not loop_state_json:
        # Loop state is empty. We are creating a new one from the inputs
        loop_state_json = {
            # Looping configs
            "current_iteration": 1,
            "max_iterations": 90,
            "conditions": [
                ["get_job_1:action_result.data.*.is_final", "is True", "undefined"]
            ],
            "max_ttl": 600,
            "delay_time": 60,
        }
    # Load state from the JSON passed to it
    loop_state = phantom.LoopState(state=loop_state_json)
    phantom.act("get job", parameters=parameters, name="get_job_1", assets=["splunk1"], callback=loop_get_job_1, loop_state=loop_state.to_json())
    return
```

`max_ttl` changed to 5400 by the user, so it is the loop's overall limit in seconds.

Notes: `max_ttl` defaults to 600 (likely 10 minutes for the whole loop, shorter than 90 x 60 s); the
wrapper sets it to cover 90 iterations. With several job IDs in `parameters`, whether `is True` needs
every result final is unknown; the wrapper checks that itself.

## 3. The investigation's ID after the child finishes

In `atc_done`, try these and log what each returns:

```python
phantom.debug(phantom.collect2(container=container, datapath=["start_investigations_2:action_result.data.*.id"]))
phantom.debug(phantom.collect2(container=container, datapath=["finding:consolidated_findings.investigation_id"]))
phantom.debug(container)
```

**Result:** which one gives the investigation ID (the `id` that **add finding or investigation note** takes)?

**Result:** 2026-12-11: both datapaths return `None`. The container's data holds the ID:
`data.investigation_id` is `null`, `data.investigation_ids` is `["b2f37ba2-8a08-43cb-9fdf-3bbd512a3b47"]`;
`data.finding_id` is the finding's ID. The wrapper reloads the container after the child
(`phantom.get_container(container["id"])`), takes the last `investigation_ids` entry, and falls back
to `finding_id` when there is none.
