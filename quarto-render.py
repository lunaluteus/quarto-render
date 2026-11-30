import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


def get_relative_path(file_path: Path, root_dir: Path) -> Path:
    """
    Get the relative path of a file from the root directory.
    Raises an error if the file is outside the root directory.
    
    Args:
        file_path: Absolute path to the file
        root_dir: Absolute path to the root directory
        
    Returns:
        Relative path from root_dir to file_path
        
    Raises:
        ValueError: If file_path is outside root_dir
    """
    try:
        return file_path.relative_to(root_dir)
    except ValueError:
        raise ValueError(f"File '{file_path}' is outside the root directory '{root_dir}'")


def main():
    parser = argparse.ArgumentParser(
        prog='quarto-render',
        usage='%(prog)s [-h] document [-r RESOURCE [RESOURCE ...]] [quarto options]',
        description="Render independent Quarto documents as if they were within a Quarto project.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
unrecognized arguments are passed to quarto render.
        
environment variables:
  QUARTO_RENDER_PROJECT_DIR     Path to the template Quarto project directory
  QUARTO_RENDER_OUTPUT_DIR      Relative path to the output directory of the template project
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
    
    # Use parse_known_args to capture all unknown args as quarto options
    args, quarto_args = parser.parse_known_args()
    args.quarto_args = quarto_args
    
    # Get environment variables
    project_dir_str = os.environ.get('QUARTO_RENDER_PROJECT_DIR')
    output_dir_str = os.environ.get('QUARTO_RENDER_OUTPUT_DIR')
    
    if not project_dir_str:
        print("Error: environment variable QUARTO_RENDER_PROJECT_DIR is not set", file=sys.stderr)
        print("Please set it to the path to your template Quarto project directory", file=sys.stderr)
        sys.exit(1)
    if not output_dir_str:
        print("Error: environment variable QUARTO_RENDER_OUTPUT_DIR is not set", file=sys.stderr)
        print("Please set it to the relative path to the output directory of the template project", file=sys.stderr)
        sys.exit(1)
    
    # Strip quotes from environment variables if present
    project_dir_str = project_dir_str.strip('"').strip("'")
    output_dir_str = output_dir_str.strip('"').strip("'")
    
    # Validate source document
    source_file = Path(args.document).resolve()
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
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)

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
            resource_path = Path(resource).resolve()
            if not resource_path.exists():
                print(f"Warning: Resource '{resource}' does not exist, skipping", file=sys.stderr)
                continue
            if not resource_path.is_file():
                print(f"Warning: Resource '{resource}' is not a file, skipping", file=sys.stderr)
                continue

            try:
                rel_path = get_relative_path(resource_path, source_dir)
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)

            # Check if the file is inside the output directory
            try:
                rel_path.relative_to(output_dir_str)
                print(f"Ignoring resource '{rel_path}' inside output directory", file=sys.stderr)
                continue
            except ValueError:
                # File is not inside output directory, proceed normally
                pass

            matches.add(str(rel_path))
    
    # Add document to matches
    matches.add(str(source_file_rel))
    
    # Check for collisions before copying any files
    for rel_path in sorted(matches):
        # Check for collision with existing files (including broken symlinks) in project directory
        target_resource_path = project_dir / rel_path
        if target_resource_path.exists() or target_resource_path.is_symlink():
            print(f"Error: File '{rel_path}' already exists in project directory '{project_dir}'", file=sys.stderr)
            sys.exit(1)

    copied_files: list[Path] = []
    created_dirs: list[Path] = []

    try:
        # Copy all files (document and resources)
        for rel_path in sorted(matches):
            source_path = source_dir / rel_path
            target_resource_path = project_dir / rel_path
            # Record only newly created ancestor directories so pre-existing empty
            # directories inside project_dir are preserved on cleanup.
            missing_dirs: list[Path] = []
            parent = target_resource_path.parent
            while parent != project_dir and project_dir in parent.parents and not parent.exists():
                missing_dirs.append(parent)
                parent = parent.parent
            if missing_dirs:
                target_resource_path.parent.mkdir(parents=True, exist_ok=True)
                created_dirs.extend(missing_dirs)
            print(f"Copying '{source_path}' to '{target_resource_path}'")
            shutil.copy2(source_path, target_resource_path)
            copied_files.append(target_resource_path)

        # Change to project directory
        os.chdir(project_dir)
        
        # Remove existing output directory in project
        project_output_dir = project_dir / output_dir_str
        if project_output_dir.exists():
            print(f"Removing existing '{output_dir_str}' in project directory")
            shutil.rmtree(project_output_dir)
        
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
                    print(f"Detected Python virtual environment in project directory: {venv_dir}")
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
            
            print(f"Using Python virtual environment: {venv_path}")
        
        quarto_cmd = ['quarto', 'render', str(source_file_rel)] + args.quarto_args
        print(f"Executing: {' '.join(quarto_cmd)}")
        result = subprocess.run(quarto_cmd, env=env, capture_output=False)
        
        if result.returncode != 0:
            print(f"Error: quarto render failed with exit code {result.returncode}", file=sys.stderr)
            sys.exit(result.returncode)
        
        # Copy output back to original directory
        if project_output_dir.exists():
            dest_output_dir = source_dir / output_dir_str
            print(f"Copying '{output_dir_str}' contents to '{dest_output_dir}' (overwriting existing files)")
            
            # Copy contents, overwriting existing files
            if dest_output_dir.exists():
                # Merge: copy tree with overwrite
                shutil.copytree(project_output_dir, dest_output_dir, dirs_exist_ok=True)
            else:
                # Fresh copy
                shutil.copytree(project_output_dir, dest_output_dir)
            
            print(f"Copy succeeded; removing source '{output_dir_str}'")
            shutil.rmtree(project_output_dir)
        else:
            print(f"No '{output_dir_str}' produced by quarto")
        
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        # Clean up: delete all copied files (document and resources) from project directory
        print("Cleaning up copied files from project directory")
        for target_resource in copied_files:
            if target_resource.is_file() or target_resource.is_symlink():
                print(f"Deleting '{target_resource.relative_to(project_dir)}' from project directory")
                target_resource.unlink()

        # Remove empty directories created during copy, deepest first
        for target_dir in sorted(set(created_dirs), key=lambda p: len(p.parts), reverse=True):
            if target_dir != project_dir and target_dir.exists() and not any(target_dir.iterdir()):
                print(f"Removing empty directory '{target_dir.relative_to(project_dir)}'")
                target_dir.rmdir()

        # Always return to original directory
        os.chdir(orig_dir)


if __name__ == '__main__':
    main()
