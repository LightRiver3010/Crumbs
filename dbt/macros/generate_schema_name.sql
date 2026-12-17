{% macro generate_schema_name(custom_schema_name, node) -%}
  {%- set default_schema = target.schema | trim -%}
  {%- if target.name == 'v2_dev' or var('single_dataset_mode', false) -%}
    {{ default_schema }}
  {%- elif custom_schema_name is none -%}
    {{ default_schema }}
  {%- else -%}
    {{ custom_schema_name | trim }}
  {%- endif -%}
{%- endmacro %}
