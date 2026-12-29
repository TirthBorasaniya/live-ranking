"""The ranking for one reader at the moment of a request.

``State`` keeps the likes and posts of the last day in memory. ``LiveRanker`` finds and orders posts from it,
by the same rules as the SQL in ``ranking``. ``check`` compares the two.
"""
