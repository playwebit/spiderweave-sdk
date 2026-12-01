from setuptools import setup, find_packages

with open("README.md", "r", encoding="utf-8") as f:
    long_description = f.read()

setup(
    name="spiderweave",
    version="1.1.1",
    author="Priyanshu Chauhan and Dr. Renu Dalal",
    author_email="",
    description="Cross-table hash architecture for tamper-proof blockchain data integrity",
    long_description=long_description,
    long_description_content_type="text/markdown",
    url="https://github.com/playwebit/spiderweave-sdk",
    packages=find_packages(),         # finds spiderweave/ and spiderweave/adapters/
    package_dir={"": "."},            # root of repo
    classifiers=[
        "Programming Language :: Python :: 3",
        "License :: OSI Approved :: MIT License",
        "Operating System :: OS Independent",
        "Topic :: Security :: Cryptography",
        "Topic :: Database",
        "Topic :: Software Development :: Libraries :: Python Modules",
    ],
    python_requires=">=3.8",
    install_requires=["requests"],
    extras_require={
        "supabase":  ["supabase>=1.0.0"],
        "postgres":  ["sqlalchemy>=1.4.0", "psycopg2-binary>=2.9.0"],
        "mysql":     ["sqlalchemy>=1.4.0", "pymysql>=1.0.0"],
        "evm":       ["web3>=6.0.0"],
        "test":      ["pytest", "sqlalchemy>=1.4.0", "web3[tester]>=6.0.0"],
        "all": [
            "supabase>=1.0.0",
            "sqlalchemy>=1.4.0",
            "psycopg2-binary>=2.9.0",
            "web3>=6.0.0",
            "requests"
        ]
    }
)
