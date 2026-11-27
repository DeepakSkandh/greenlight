import typer

app = typer.Typer(help="Greenlight: a CI-fix agent you can leave running.")


@app.command()
def version() -> None:
    """Print the version."""
    print("greenlight 0.1.0")


@app.command()
def doctor() -> None:
    """Check the environment (filled in next step)."""
    print("doctor: not implemented yet")


if __name__ == "__main__":
    app()
