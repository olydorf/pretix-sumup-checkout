from pretix_plugin_build.build import CustomBuild
from setuptools import setup

setup(cmdclass={"build": CustomBuild})
