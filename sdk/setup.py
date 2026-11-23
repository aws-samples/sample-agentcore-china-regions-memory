"""Ships agentcore_cn.pth into the site-packages root so routing is enabled at interpreter startup."""
import os
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithPth(build_py):
    def run(self):
        super().run()
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agentcore_cn.pth")
        shutil.copy(src, os.path.join(self.build_lib, "agentcore_cn.pth"))


setup(cmdclass={"build_py": BuildWithPth})
