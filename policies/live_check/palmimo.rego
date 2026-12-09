package live_check_advice

import rego.v1

import data.live_check_advice.builtin

# Names under data.reserved (model/reserved.json) belong to the library and must be declared in the registry.
# Anything else is an app's own name: only its shape and value type are checked.

scope_name := "palmimo_observability"

name_shape := `^[a-z0-9_]+(\.[a-z0-9_]+)*$`

# OTLP value types of an attribute that the exporters accept as plain data.
plain_types := {"string", "int", "double", "boolean", "string[]", "int[]", "double[]", "boolean[]"}

in_scope if input.instrumentation_scope.name == scope_name

reserved(name) if name in data.reserved.names

reserved(name) if {
	some prefix in data.reserved.prefixes
	startswith(name, prefix)
}

# 1. a reserved attribute key the registry does not declare
deny contains builtin.make_advice("undeclared_reserved_attribute", "violation", {"attribute_name": key}, msg) if {
	key := input.sample.attribute.name
	reserved(key)
	not data.attributes_set[key]
	msg := sprintf("Attribute '%s' is in a namespace the library reserves but is not declared in the registry.", [key])
}

# 2. a reserved name that the registry does not declare: spans and span events of the library's scope,
# events and metrics from any scope. weaver's missing_event and missing_metric are filtered out (.weaver.toml)
# because they also fire on an app's own names.
declared_span(name) if data.span_names_set[name]

# A span name template with a placeholder that is not an enum (`execute_tool {gen_ai.tool.name}`) declares every
# name that starts with its literal part.
declared_span(name) if {
	some prefix in data.span_name_prefixes
	startswith(name, prefix)
}

deny contains builtin.make_advice_with_signal_info("undeclared_span", "violation", {"span_name": name}, name, "span", msg) if {
	in_scope
	name := input.sample.span.name
	reserved(name)
	not declared_span(name)
	msg := sprintf("Span '%s' is reserved by the library but not declared in the registry.", [name])
}

deny contains builtin.make_advice_with_signal_info("undeclared_span_event", "violation", {"span_event_name": name}, name, "span", msg) if {
	in_scope
	name := input.sample.span_event.name
	reserved(name)
	not data.span_event_names_set[name]
	msg := sprintf("Span event '%s' is reserved by the library but not declared in the registry.", [name])
}

deny contains builtin.make_advice_with_signal_info("undeclared_event", "violation", {"event_name": name}, name, "log", msg) if {
	name := input.sample.log.event_name
	reserved(name)
	not data.event_names_set[name]
	msg := sprintf("Event '%s' is reserved by the library but not declared in the registry.", [name])
}

deny contains builtin.make_advice_with_signal_info("undeclared_metric", "violation", {"metric_name": name}, name, "metric", msg) if {
	name := input.sample.metric.name
	reserved(name)
	not data.metric_names_set[name]
	msg := sprintf("Metric '%s' is reserved by the library but not declared in the registry.", [name])
}

# 3. an attribute that the matched signal does not carry (upstream keys included)
# A span group is identified by `type` (its `name` is a template object), an attribute group by `id`.
group_label := input.registry_group.type if input.registry_group.type
else := input.registry_group.name if is_string(input.registry_group.name)
else := input.registry_group.id

deny contains builtin.make_advice("attribute_not_on_signal", "violation", {"attribute_name": key}, msg) if {
	key := input.sample.attribute.name
	input.registry_group
	not key in {a.key | some a in input.registry_group.attributes}
	msg := sprintf("Attribute '%s' is not declared on '%s'.", [key, group_label])
}

# 4. an app's own attribute: name shape and plain value type
deny contains builtin.make_advice("invalid_app_attribute_name", "violation", {"attribute_name": key}, msg) if {
	key := input.sample.attribute.name
	not reserved(key)
	not input.registry_attribute
	not regex.match(name_shape, key)
	msg := sprintf("Attribute name '%s' must match %s.", [key, name_shape])
}

deny contains builtin.make_advice("invalid_app_attribute_type", "violation", {"attribute_name": key}, msg) if {
	key := input.sample.attribute.name
	not reserved(key)
	not input.registry_attribute
	not input.sample.attribute.type in plain_types
	msg := sprintf("Attribute '%s' has type '%s'; only strings, numbers, booleans and arrays of them are plain data.", [key, input.sample.attribute.type])
}

deny contains builtin.make_advice("invalid_app_span_name", "violation", {"span_name": name}, msg) if {
	in_scope
	name := input.sample.span.name
	not reserved(name)
	not regex.match(name_shape, name)
	msg := sprintf("App span name '%s' must match %s.", [name, name_shape])
}

# 5. the library stamps every scope with the registry's schema_url
deny contains builtin.make_advice("schema_url_mismatch", "violation", {"schema_url": input.instrumentation_scope.schema_url}, msg) if {
	in_scope
	some kind in {"span", "log", "metric"}
	input.sample[kind]
	input.instrumentation_scope.schema_url != data.schema_url
	msg := sprintf("Scope '%s' has schema_url '%v', the registry's is '%s'.", [scope_name, input.instrumentation_scope.schema_url, data.schema_url])
}
