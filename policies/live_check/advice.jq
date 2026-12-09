# The default preprocessor's keys, copied from weaver 0.29.0 (setting a preprocessor replaces it; recheck them when
# weaver is upgraded), with `entities` left empty because this registry declares none, plus the names it declares.
# A span name template that names an enum attribute is expanded to one name per member.
def enum_values($key):
  [(.registry.registry.attributes[]? | select(.key == $key) | .type.members[]?.value)];
. as $root
| ($root.registry.registry.attributes // []) as $attrs
| def expand($tpl):
    if ($tpl | test("\\{[^}]+\\}")) then
      ($tpl | capture("\\{(?<k>[^}]+)\\}")) as $c
      | [$attrs[] | select(.key == $c.k) | .type.members[]?.value | tostring] as $vals
      | if ($vals | length) == 0 then [] else [$vals[] as $v | $tpl | sub("\\{[^}]+\\}"; $v)] end
    else [$tpl] end;
  {
  "attributes_set": (.semconv_attributes | keys | reduce .[] as $attr ({}; . + {($attr): true})),
  "deprecated_attributes_set": (.semconv_attributes | to_entries | map(select(.value.deprecated != null)) | map(.key) | reduce .[] as $attr ({}; . + {($attr): true})),
  "templates_set": (.semconv_templates | keys | reduce .[] as $template ({}; . + {($template): true})),
  "namespaces_to_check_set": (
    .semconv_attributes | keys |
    reduce .[] as $attr_name ({}; . + reduce range(1; ($attr_name | split(".") | length)) as $i ({}; . + {($attr_name | split(".") | .[0:$i] | join(".")): true}))
  ),
  "schema_url": .registry.schema_url,
  "entities": {},
  "span_names_set": (
    [.registry.registry.spans[]? | (.name.templates // [])[] | .pattern | expand(.)[]] | reduce .[] as $n ({}; . + {($n): true})
  ),
  "event_names_set": (
    [.registry.registry.events[]? | select(.annotations.palmimo.signal != "span_event") | .name] | reduce .[] as $n ({}; . + {($n): true})
  ),
  "span_name_prefixes": (
    [.registry.registry.spans[]? | (.name.templates // [])[] | .pattern
      | select(test("\\{[^}]+\\}")) | select(expand(.) | length == 0) | split("{")[0]]
  ),
  "metric_names_set": (
    [.registry.registry.metrics[]? | .name] | reduce .[] as $n ({}; . + {($n): true})
  ),
  "span_event_names_set": (
    [.registry.registry.events[]? | select(.annotations.palmimo.signal == "span_event") | .name] | reduce .[] as $n ({}; . + {($n): true})
  )
}
