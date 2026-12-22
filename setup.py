"""
Setup configuration for m-hass-api package.
"""

from setuptools import find_packages, setup

with open("README.md", "r", encoding="utf-8") as fh:
    long_description = fh.read()

setup(
    name="m-hass-api",
    version="0.6.0",
    author="Maksym Kozlenko",
    author_email="max@kozlenko.info",
    description="Python package for Home Assistant API with real-time WebSocket state monitoring",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/maxim75/m-hass-api",
    license_expression="MIT",
    project_urls={
        "Bug Tracker": "https://github.com/maxim75/m-hass-api/issues",
        "Documentation": "https://github.com/maxim75/m-hass-api/blob/main/README.md",
        "Source Code": "https://github.com/maxim75/m-hass-api",
    },
    packages=find_packages(exclude=["tests", "tests.*"]),
    classifiers=[
        "Development Status :: 3 - Alpha",
        "Intended Audience :: Developers",
        "Topic :: Software Development :: Libraries :: Python Modules",
        "Programming Language :: Python :: 3",
        "Programming Language :: Python :: 3.11",
        "Programming Language :: Python :: 3.12",
        "Programming Language :: Python :: 3.13",
        "Programming Language :: Python :: 3.14",
        "Operating System :: OS Independent",
    ],
    python_requires=">=3.11",
    install_requires=[
        "requests>=2.34.2",
        "websocket-client>=1.9.2",
        "python-dotenv>=1.2.4",
        "pandas>=3.1.2",
    ],
    extras_require={
        "dev": [
            "pytest>=9.2.0",
            "pytest-cov>=7.1.0",
            "black>=26.12.0",
            "flake8>=7.5.0",
            "mypy>=2.5.0",
        ],
    },
    keywords="home-assistant api websocket rest client home automation",
    entry_points={
        "console_scripts": [
            "m-hass-api=m_hass_api.run:main",
        ],
    },
)