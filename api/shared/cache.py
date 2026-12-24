import os
import logging
from uuid import uuid4

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry


CACHE_ERROR = object()


def _redis_client(*, retry=True):
    options = {} if retry else {'retry': Retry(NoBackoff(), 0)}
    return redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'], ssl=True, **options)


def get_cache(name, *, required=False, initial_value=None):
    try:
        r = _redis_client()
        value = r.get(name)

        if value is None and initial_value is not None:
            r = _redis_client(retry=False)

            if r.set(name, initial_value, nx=True):
                return initial_value

            value = r.get(name)

        return value.decode('utf-8') if value is not None else None

    except Exception as e:
        if required:
            logging.error(f'{e}')
            return CACHE_ERROR

        return None


def set_cache(name, value, expire=3600, *, generation=None):
    try:
        r = _redis_client(retry=generation is None)

        if generation is not None:
            # A failed source write leaves the new generation pointing to the existing data.
            return r.eval(
                "redis.call('SET', KEYS[1], ARGV[1]); "
                "redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3]); return 1",
                2, generation, name, uuid4().hex, value, expire,
            ) == 1

        return r.set(name=name, value=value, ex=expire)

    except Exception as e:
        if generation is not None:
            logging.error(f'{e}')

        return False


def scan_cache(match, *, required=False):
    names = []

    try:
        r = _redis_client()

        for name in r.scan_iter(match=match):
            names.append(name.decode('utf-8'))

        return names

    except Exception as e:
        if required:
            logging.error(f'{e}')
            return CACHE_ERROR

        return []


def delete_cache(names):
    try:
        r = _redis_client()
        return r.delete(*names)

    except Exception:
        return -1
