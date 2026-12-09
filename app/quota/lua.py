from __future__ import annotations

RESERVE_SCRIPT = """
local spent = tonumber(redis.call('GET', KEYS[1]) or '0')
local reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2])
if spent + reserved + amount > limit then
  return -1
end
redis.call('INCRBY', KEYS[2], amount)
redis.call('ZADD', KEYS[3], ARGV[3], ARGV[4])
return spent + reserved + amount
"""

SETTLE_SCRIPT = """
if redis.call('ZREM', KEYS[3], ARGV[3]) == 0 then
  return -1
end
local amount = tonumber(ARGV[1])
local actual = tonumber(ARGV[2])
local reserved = tonumber(redis.call('GET', KEYS[2]) or '0')
local next_reserved = reserved - amount
if next_reserved < 0 then next_reserved = 0 end
redis.call('SET', KEYS[2], next_reserved)
if actual > 0 then
  redis.call('INCRBY', KEYS[1], actual)
end
return next_reserved
"""

RATE_LIMIT_SCRIPT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
if count > tonumber(ARGV[1]) then
  return 0
end
return count
"""
