import os
import logging
import redis


CACHE_ERROR = object()


def get_cache(name, *, required=False):
    try:
        r = redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'], ssl=True)
        value = r.get(name)
        return value.decode('utf-8') if value is not None else None

    except Exception as e:
        if required:
            logging.error(f'{e}')
            return CACHE_ERROR

        return None


def set_cache(name, value, expire=3600):
    try:
        r = redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'], ssl=True)
        return r.set(name=name, value=value, ex=expire)

    except Exception:
        return False


def scan_cache(match, *, required=False):
    names = []

    try:
        r = redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'], ssl=True)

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
        r = redis.Redis(host=os.environ['REDIS_HOST'], port=int(os.environ['REDIS_PORT']), password=os.environ['REDIS_PASSWORD'], ssl=True)
        return r.delete(*names)

    except Exception:
        return -1
