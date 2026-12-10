Round {{ loop.round }}/{{ loop.max }}. Fix:
{% for item in feedback %}- {{ item.step }}: {{ item.summary }}
{% endfor %}
