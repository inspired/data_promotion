**Unreleased**

* **promote data** takes `select`: a JSON list of `{forwarder, index, earliest, latest}` slices to promote exactly, in one job. With it, `forwarders`, `earliest` and `index_filter` are left empty, so they are no longer required. Needs `promotion_control` 3.4.0 and TA-promotion_agent 3.1.0 on the forwarders.
