**Unreleased**

* **promote data** takes `select`: a JSON list of `{forwarder, index, earliest, latest}` slices to promote exactly, in one job. With it, `forwarders`, `earliest` and `index_filter` are left empty, so they are no longer required.
