import sys


MIN_PYTHON = (3, 11)


def is_supported_python(version_info):
    return tuple(version_info[:2]) >= MIN_PYTHON


def main():
    return 0 if is_supported_python(sys.version_info) else 1


if __name__ == "__main__":
    sys.exit(main())
