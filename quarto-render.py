import argparse
import os
import shutil
import subprocess
import sys
from contextlib import ExitStack
from errno import EACCES, EAGAIN, EEXIST, ENOENT, ENOTEMPTY
from pathlib import Path
from tempfile import TemporaryDirectory


def get_relative_path(file_path: Path, root_dir: Path) -> Path:
    """
    Get the staging path of a file relative to the root directory.
    Preserve in-tree links' names and reject targets outside the root directory.
    
    Args:
        file_path: Absolute path to the file
        root_dir: Absolute path to the root directory
        
    Returns:
        Relative path from root_dir to file_path
        
    Raises:
        ValueError: If file_path is outside root_dir
    """
    resolved_path = file_path.resolve()
    try:
        resolved_relative = resolved_path.relative_to(root_dir)
    except ValueError:
        raise ValueError(f"File '{resolved_path}' is outside the root directory '{root_dir}'") from None

    normalized_path = Path(os.path.normpath(file_path))
    # A parent segment after a directory symlink can change which directory it names.
    if normalized_path.is_relative_to(root_dir) and (
        ".." not in file_path.parts
        or normalized_path.parent.resolve() == file_path.parent.resolve()
    ):
        return normalized_path.relative_to(root_dir)
    return resolved_relative


def remove_empty_directory(directory: Path):
    try:
        directory.rmdir()
    except OSError as error:
        if error.errno not in (ENOENT, ENOTEMPTY, EEXIST):
            raise


def lock_project(project_dir: Path, cleanup: ExitStack):
    # Keep one lock file per template so concurrent processes always lock the same file.
    lock = cleanup.enter_context((project_dir / ".quarto-render.lock").open("a+b"))
    try:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (EACCES, EAGAIN):
            raise RuntimeError(f"Another quarto-render is using template project '{project_dir}'.") from error
        raise


def main():
    parser = argparse.ArgumentParser(
        prog='quarto-render',
        usage='%(prog)s [-h] document [-r RESOURCE [RESOURCE ...]] [quarto options]',
        description="Render independent Quarto documents as if they were within a Quarto project.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,  # Forward Quarto's --output instead of matching --output-dir.
        epilog="""
unrecognized arguments are passed to quarto render.
        
environment variables:
  QUARTO_RENDER_PROJECT_DIR     Path to the template Quarto project directory
  QUARTO_RENDER_OUTPUT_DIR      Output path relative to the current working directory
        """
    )
    
    parser.add_argument(
        '-r', '--resources',
        action='extend',
        nargs='+',
        metavar='RESOURCE',
        help='Paths to resources (e.g., images or bibliography files) to copy alongside the document. Accept multiple files and shell-supported glob patterns.'
    )
    
    parser.add_argument(
        'document',
        help='Path to the Quarto document to render'
    )
    parser.add_argument(
        '--output-dir',
        metavar='DIR',
        help='Relative directory for copied output (defaults to QUARTO_RENDER_OUTPUT_DIR)'
    )
    
    # Use parse_known_args to capture all unknown args as quarto options
    args, quarto_args = parser.parse_known_args()
    args.quarto_args = quarto_args
    output_to_stdout = False
    for index, arg in enumerate(quarto_args):
        if arg in ("--output", "-o"):
            output_to_stdout = quarto_args[index + 1:index + 2] == ["-"]
        elif arg.startswith(("--output=", "-o=")):
            output_to_stdout = arg.partition("=")[2] == "-"
    status_stream = sys.stderr if output_to_stdout else sys.stdout
    
    # Get environment variables
    project_dir_str = os.environ.get('QUARTO_RENDER_PROJECT_DIR')
    output_dir_str = args.output_dir or os.environ.get('QUARTO_RENDER_OUTPUT_DIR')
    
    if not project_dir_str:
        print("Error: environment variable QUARTO_RENDER_PROJECT_DIR is not set", file=sys.stderr)
        print("Please set it to the path to your template Quarto project directory", file=sys.stderr)
        sys.exit(1)
    if not output_dir_str and not output_to_stdout:
        print("Error: environment variable QUARTO_RENDER_OUTPUT_DIR is not set", file=sys.stderr)
        print("Set it to a relative output directory or pass --output-dir", file=sys.stderr)
        sys.exit(1)
    
    # Strip quotes from environment variables if present
    project_dir_str = project_dir_str.strip('"').strip("'")
    output_dir = Path(output_dir_str.strip('"').strip("'")).resolve() if output_dir_str else None
    
    # Validate source document
    source_file = Path(args.document).absolute()
    if not source_file.exists():
        print(f"Error: File '{source_file}' does not exist", file=sys.stderr)
        sys.exit(1)
    if not source_file.is_file():
        print(f"Error: '{source_file}' is not a file", file=sys.stderr)
        sys.exit(1)
    
    # Setup paths
    project_dir = Path(project_dir_str).resolve()
    orig_dir = Path.cwd()
    
    # Calculate relative path of source file from current directory
    try:
        source_file_rel = get_relative_path(source_file, orig_dir)
    except ValueError as error:
        parser.exit(1, f"Error: {error}\n")

    source_dir = orig_dir
    
    # Check if project directory exists
    if not project_dir.exists():
        print(f"Error: Project directory '{project_dir}' does not exist", file=sys.stderr)
        sys.exit(1)

    # Collect all resource files. Any glob expansion is performed by the shell
    # before this program starts.
    matches = set()
    if args.resources:
        for resource in args.resources:
            resource_path = Path(resource).absolute()
            if not resource_path.exists():
                print(f"Warning: Resource '{resource}' does not exist, skipping", file=sys.stderr)
                continue
            if not resource_path.is_file():
                print(f"Warning: Resource '{resource}' is not a file, skipping", file=sys.stderr)
                continue

            try:
                rel_path = get_relative_path(resource_path, source_dir)
            except ValueError as error:
                parser.exit(1, f"Error: {error}\n")

            # A dedicated output folder may contain artifacts from previous renders.
            if (
                output_dir is not None
                and output_dir != source_dir
                and resource_path.parent.resolve().is_relative_to(output_dir)
            ):
                print(f"Ignoring resource '{rel_path}' inside output directory", file=sys.stderr)
                continue

            matches.add(str(rel_path))
    
    # Add document to matches
    matches.add(str(source_file_rel))
    
    cleanup = ExitStack()
    try:
        lock_project(project_dir, cleanup)
        # Check for collisions before copying any files.
        for rel_path in matches:
            if (project_dir / rel_path).exists():
                raise FileExistsError(f"File '{rel_path}' already exists in project directory '{project_dir}'")

        for rel_path in matches:
            source_path = source_dir / rel_path
            target_resource_path = project_dir / rel_path
            for relative_parent in reversed(Path(rel_path).parents[:-1]):
                directory = project_dir / relative_parent
                try:
                    directory.mkdir()
                except FileExistsError:
                    if not directory.is_dir():
                        raise
                else:
                    cleanup.callback(remove_empty_directory, directory)

            print(f"Copying '{source_path}' to '{target_resource_path}'", file=status_stream)
            with source_path.open("rb") as source, target_resource_path.open("xb") as target:
                cleanup.callback(target_resource_path.unlink, missing_ok=True)
                shutil.copyfileobj(source, target)
            shutil.copystat(source_path, target_resource_path)

        # Detect and activate virtual environment if present
        venv_activated = False
        venv_dirs = ['.venv', 'venv', '.env']
        
        for venv_dir in venv_dirs:
            venv_path = project_dir / venv_dir
            if venv_path.exists() and venv_path.is_dir():
                # Check for activation script
                if sys.platform == 'win32':
                    activate_script = venv_path / 'Scripts' / 'activate.bat'
                else:
                    activate_script = venv_path / 'bin' / 'activate'
                
                if activate_script.exists():
                    print(f"Detected Python virtual environment in project directory: {venv_dir}", file=status_stream)
                    venv_activated = True
                    break
        
        # Build and execute quarto command
        env = os.environ.copy()
        if venv_activated:
            # Modify environment to use the virtual environment
            if sys.platform == 'win32':
                venv_scripts = venv_path / 'Scripts'
                # Prepend venv Scripts to PATH
                env['PATH'] = f"{venv_scripts}{os.pathsep}{env.get('PATH', '')}"
                env['VIRTUAL_ENV'] = str(venv_path)
                # Unset PYTHONHOME if set
                env.pop('PYTHONHOME', None)
            else:
                venv_bin = venv_path / 'bin'
                # Prepend venv bin to PATH
                env['PATH'] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
                env['VIRTUAL_ENV'] = str(venv_path)
                env.pop('PYTHONHOME', None)
            
            print(f"Using Python virtual environment: {venv_path}", file=status_stream)
        
        # Give Quarto a fresh output location so it can preserve existing template output.
        with TemporaryDirectory(prefix=".quarto-render-", dir=project_dir) as scratch:
            project_output_dir = Path(scratch) / "output"
            quarto_cmd = [
                'quarto', 'render', os.path.join(".", source_file_rel),
                '--output-dir', str(project_output_dir.relative_to(project_dir)),
                *args.quarto_args,
            ]
            print(f"Executing: {' '.join(quarto_cmd)}", file=status_stream)
            result = subprocess.run(quarto_cmd, cwd=project_dir, env=env, capture_output=False)

            if result.returncode != 0:
                print(f"Error: quarto render failed with exit code {result.returncode}", file=sys.stderr)
                sys.exit(result.returncode)

            if output_dir is not None and project_output_dir.exists():
                print(f"Copying rendered output to '{output_dir}' (overwriting existing files)", file=status_stream)
                shutil.copytree(project_output_dir, output_dir, dirs_exist_ok=True)
            elif not output_to_stdout:
                print("No output produced by quarto", file=status_stream)
        
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        cleanup.close()


if __name__ == '__main__':
    main()
