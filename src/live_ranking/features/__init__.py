"""Features that count events, defined once and computed by two engines.

A definition file names each feature. ``batch`` computes them with SQL, for training. The Flink job in
``streaming`` keeps the same numbers up to date, for live use. Neither has code for a single feature.
``parity`` compares them.

Both work on two tables. ``events`` has the columns ``event`` (what happened), ``time_us`` (when it became
known), ``counted_us`` (the moment that it counts for), ``sign``, and the key and value columns that the
definitions name. ``requests`` has ``id``, ``time_us`` and the key columns. Both engines follow these rules:

1. An event counts for a request if it became known before the request. At the same microsecond, it does not.
2. A window moves in steps. It covers the current step so far, and as many whole steps before it as fit into
   its length. A window of one hour with steps of five minutes covers 60 to 65 minutes.
3. An event with the sign -1 undoes an earlier one: it is taken out of the step that the earlier one counted
   for. Its ``counted_us`` is therefore the time of the earlier event.
4. If a key of the request is missing, the feature has its default, or no value.
"""
