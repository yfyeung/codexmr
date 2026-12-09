from setuptools import Distribution, setup
from setuptools.command.bdist_wheel import bdist_wheel


class MagpieDistribution(Distribution):
    def has_ext_modules(self):
        # Install the bundled executable in platlib alongside the Python code.
        return True


class MagpieWheel(bdist_wheel):
    """The vendored Magpie executable is a static Linux amd64 binary."""

    def finalize_options(self):
        super().finalize_options()
        self.root_is_pure = False

    def get_tag(self):
        # The static executable has no shared-library dependencies.
        return "py3", "none", "manylinux_2_17_x86_64"


setup(distclass=MagpieDistribution, cmdclass={"bdist_wheel": MagpieWheel})
