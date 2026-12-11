#!/usr/bin/env python3

import os
import subprocess
import yaml
from datetime import datetime
import shutil
import re
import argparse
import socket
import time
from pathlib import Path
from surfex_configuration import (
    load_surfex_configuration,
    load_surfex_environment,
    resolve_surfex_executable,
)

def is_port_available(port):
    """Check if a port is available for binding."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(('localhost', port))
            return True
        except OSError:
            return False

def detect_osvas_root():
    """Detect OSVAS root directory from script location.
    
    The script is located at $OSVAS/scripts/python_scripts/surfex_OSVAS_run_atos.py
    So we go up 2 levels from the script directory to find the OSVAS root.
    """
    script_dir = Path(__file__).resolve().parent
    osvas_root = script_dir.parent.parent
    return str(osvas_root)

def parse_args():
    parser = argparse.ArgumentParser(description="Run OSVAS workflow for one or more stations on ATOS")
    parser.add_argument('--stations', nargs='*', help='List of station names to process (overrides STATION_NAME env var)')
    parser.add_argument('--condaenv', help='Conda environment name (overrides CONDAENV env var)')
    parser.add_argument('--osvas', help='OSVAS root directory (overrides OSVAS env var)')
    parser.add_argument('--harpscripts', help='HARP scripts directory (overrides HARPSCRIPTS env var)')
    return parser.parse_args()


def resolve_harpscripts_root(args, osvas_root):
    """Resolve a valid HARPSCRIPTS directory without modifying the HARPSCRIPTS repository."""
    candidates = []
    if args.harpscripts:
        candidates.append(args.harpscripts)
    if 'HARPSCRIPTS' in os.environ and os.environ['HARPSCRIPTS'].strip():
        candidates.append(os.path.expanduser(os.environ['HARPSCRIPTS']))
    candidates.append(os.path.expanduser('~/operharpverif'))
    candidates.append(os.path.join(osvas_root, 'HARPSCRIPTS'))

    for candidate in candidates:
        if Path(candidate).expanduser().exists():
            return str(Path(candidate).expanduser().resolve())
    # Last resort: use the default path under OSVAS if nothing else exists
    return str(Path(os.path.join(osvas_root, 'HARPSCRIPTS')).resolve())

args = parse_args()

# Load conda environment (equivalent to module load conda and conda activate)
#subprocess.run(['module', 'load', 'conda/24.11.3-2'], check=True)

# Set environment variables with command line overrides or defaults
if args.condaenv:
    os.environ['CONDAENV'] = args.condaenv
elif 'CONDAENV' not in os.environ:
    os.environ['CONDAENV'] = 'OSVHARP'

# Set OSVAS with detection from script location
if args.osvas:
    os.environ['OSVAS'] = args.osvas
elif 'OSVAS' not in os.environ:
    os.environ['OSVAS'] = detect_osvas_root()

# Set HARPSCRIPTS with intelligent defaults
os.environ['HARPSCRIPTS'] = resolve_harpscripts_root(args, os.environ['OSVAS'])
print(f"Using HARPSCRIPTS directory: {os.environ['HARPSCRIPTS']}")

#subprocess.run(['conda', 'activate', os.environ['CONDAENV']], shell=True, check=True)

# Determine stations to process
if args.stations:
    stations_to_process = args.stations
else:
    stations_to_process = [os.environ.get('STATION_NAME', 'Majadas_del_tietar')]

# Collect Step 3 (Run SURFEX) timings for every station/expname, to be
# summarised on screen once all stations have been processed
step3_timings = []

# Process each station
for station_name in stations_to_process:
    print(f"\n{'='*60}")
    print(f"Processing station: {station_name}")
    print(f"{'='*60}")

    os.environ['STATION_NAME'] = station_name

    yaml_file = f"{os.environ['OSVAS']}/config_files/Stations/{station_name}/{station_name}.yml"

    with open(yaml_file, 'r') as f:
        config = yaml.safe_load(f)

    # Read execution control
    create_forcing = config['OSVAS_steps'].get('Create_forcing', False)
    get_validation = config['OSVAS_steps'].get('Get_validation', False)
    run_surfex = config['OSVAS_steps'].get('Run_surfex', False)
    extract_model_sqlites = config['OSVAS_steps'].get('Extract_model_sqlites', False)
    run_harp = config['OSVAS_steps'].get('Run_HARP', False)
    display_harp = config['OSVAS_steps'].get('Display_HARP', False)
    expnames = config['OSVAS_steps'].get('Expnames', [])
    external_expnames = config['OSVAS_steps'].get('Expnames_external', [])

    # Read initialization flags
    init_cfg = config.get('Initialization_data', {})
    init_to_namelist = init_cfg.get('Init_to_namelist', False)
    init_to_prep = init_cfg.get('Init_to_prep', False)

    # Jupyter settings
    jupyter = True
    extension = '.ipynb' if jupyter else '.py'

    def run_notebook(script_path, ldelete=False):
        if jupyter:
            py_path = script_path.replace('.ipynb', '.py')
            output_dir = os.path.dirname(py_path)
            output_base = os.path.splitext(os.path.basename(py_path))[0]
            try:
                subprocess.run(
                    ['jupyter', 'nbconvert', '--to', 'python', script_path,
                     '--output', output_base, '--output-dir', output_dir],
                    check=True
                )
                print(f"Converted notebook to {py_path}")
                subprocess.run(['python3', py_path], check=True)
            finally:
                if os.path.exists(py_path) and ldelete:
                    os.remove(py_path)
        else:
            subprocess.run(['python3', script_path], check=True)

    print(f"Starting OSVAS workflow on ATOS for {station_name}...")

    # Step 1: Create forcing data
    if create_forcing:
        print("▶ Running Step 1: Create forcing data")
        forcing_script = f"{os.environ['OSVAS']}/scripts/notebooks/WRITE_Station_forcing{extension}"
        run_notebook(forcing_script)
    else:
        print("⏩ Skipping Step 1: Create forcing data")

    # Step 2: Get validation data
    if get_validation:
        print("▶ Running Step 2: Get validation data")
        validation_script = f"{os.environ['OSVAS']}/scripts/notebooks/Flux_downloader{extension}"
        run_notebook(validation_script)
    else:
        print("⏩ Skipping Step 2: Get validation data")

    # Step 2b: Estimate albedos from validation data (if enabled)
    estimate_albedo = config.get('Station_metadata', {}).get('estimate_albedo', False)
    if estimate_albedo and get_validation:
        print("▶ Running Step 2b: Estimate surface albedos from validation data")
        try:
            # Get validation period from config
            run_start = config['Forcing_data'].get('run_start', '').split()[0]
            run_end = config['Forcing_data'].get('run_end', '').split()[0]
            
            # Run albedo estimation
            subprocess.run([
                'python3', 
                f"{os.environ['OSVAS']}/scripts/python_scripts/estimate_albedo.py",
                os.environ['STATION_NAME'],
                os.environ['OSVAS'],
                '--run-period', run_start, run_end
            ], check=True)
            
            # Update namelists with estimated albedos
            print("▶ Updating experiment namelists with estimated albedos")
            subprocess.run([
                'python3',
                f"{os.environ['OSVAS']}/scripts/python_scripts/update_namelist_albedos.py",
                os.environ['STATION_NAME'],
                os.environ['OSVAS'],
                '--expnames'] + expnames,
                check=True
            )
            print("✅ Albedo estimation and namelist update completed")
        except subprocess.CalledProcessError as e:
            print(f"⚠️  Warning: Albedo estimation failed: {e}")
            print("   Continuing with original namelists...")
    elif estimate_albedo and not get_validation:
        print("⏩ Skipping Step 2b: estimate_albedo=true but Get_validation=false")
    else:
        print("⏩ Skipping Step 2b: Estimate albedos (estimate_albedo=false)")


    # Step 2c: Estimate monthly LAIs from Sentinel LAI a Copernicus global land service (CGLS) product
    # if enabled
    estimate_lai = config.get('Station_metadata', {}).get('estimate_lai', False)
    if estimate_lai and get_validation:
        print("▶ Running Step 2c: Estimate monthly LAIs from Copernicus data")
        try:
            # Get forcing period from config
            run_start = config['Forcing_data'].get('run_start', '').split()[0]
            run_end = config['Forcing_data'].get('run_end', '').split()[0]
            
            # Run albedo estimation
            subprocess.run([
                'python3', 
                f"{os.environ['OSVAS']}/scripts/python_scripts/estimate_lai.py",
                os.environ['STATION_NAME'],
                os.environ['OSVAS'],
                '--run-period', run_start, run_end
            ], check=True)
            
            # Update namelists with estimated albedos
            print("▶ Updating experiment namelists with estimated albedos")
            subprocess.run([
                'python3',
                f"{os.environ['OSVAS']}/scripts/python_scripts/update_namelist_lais.py",
                os.environ['STATION_NAME'],
                os.environ['OSVAS'],
                '--expnames'] + expnames,
                check=True
            )
            print("✅ Albedo estimation and namelist update completed")
        except subprocess.CalledProcessError as e:
            print(f"⚠️  Warning: LAI estimation failed: {e}")
            print("   Continuing with original namelists...")
    elif estimate_lai and not get_validation:
        print("⏩ Skipping Step 2c: estimate_lai=true but Get_validation=false")
    else:
        print("⏩ Skipping Step 2c: Estimate lai (estimate_lai=false)")





    # Step 3: Configure and run SURFEX simulations
    if run_surfex:
        print("▶ Running Step 3: Run SURFEX offline simulations")
        surfex_config_path = (Path(os.environ['OSVAS']) / 'config_files/SURFEX/surfex_configuration.yaml').resolve()
        
        # Get dates
        run_start = config['Forcing_data']['run_start']
        run_end = config['Forcing_data']['run_end']
        forcing_format = config['Forcing_data']['forcing_format'].upper()
        
        start_dt = datetime.strptime(run_start, '%Y-%m-%d %H:%M:%S')
        year_start = start_dt.year
        month_start = start_dt.month
        day_start = start_dt.day
        seconds_since_midnight = start_dt.hour * 3600 + start_dt.minute * 60 + start_dt.second
        surfex_base_environment = os.environ.copy()
        
        for expname in expnames:
            expname_st = time.time()

            surfex_settings = load_surfex_configuration(surfex_config_path, 'atos', expname)
            surfex_home = surfex_settings['surfex_home']
            surfex_profile = surfex_settings['surfex_profile']
            surfex_exe = surfex_settings['surfex_exe']
            paramfiles = surfex_settings['paramfiles']
            physiography_paths = surfex_settings['physiography_paths']

            surfex_environment = load_surfex_environment(
                surfex_home, surfex_profile, surfex_exe, surfex_base_environment
            )
            os.environ.clear()
            os.environ.update(surfex_environment)
            offline_binary = resolve_surfex_executable(surfex_exe, 'OFFLINE')
            print(f"Using OFFLINE executable: {offline_binary}")

            run_dir = f"{os.environ['OSVAS']}/RUNS/{os.environ['STATION_NAME']}/{expname}/run/"
            out_dir = f"{os.environ['OSVAS']}/RUNS/{os.environ['STATION_NAME']}/{expname}/output/"
            os.makedirs(run_dir, exist_ok=True)
            os.makedirs(out_dir, exist_ok=True)
            
            # Link forcings
            forcing_nc = f"{os.environ['OSVAS']}/forcings/{os.environ['STATION_NAME']}/FORCING.nc"
            if os.path.exists(forcing_nc):
                dst = f"{run_dir}/FORCING.nc"
                if os.path.lexists(dst):
                    os.unlink(dst)
                os.symlink(forcing_nc, dst)
            forcing_dir = f"{os.environ['OSVAS']}/forcings/{os.environ['STATION_NAME']}/"
            for txt in os.listdir(forcing_dir):
                if txt.endswith('.txt'):
                    dst = f"{run_dir}/{txt}"
                    if os.path.lexists(dst):
                        os.unlink(dst)
                    os.symlink(f"{forcing_dir}/{txt}", dst)
            
            # Copy namelist
            shutil.copy(f"{os.environ['OSVAS']}/namelists/{os.environ['STATION_NAME']}/OPTIONS.nam_{expname}", f"{run_dir}/OPTIONS.nam")
            
            # Link physiography (ATOS specific)
            physio_paths = [paramfiles, *physiography_paths]
            for p in physio_paths:
                if os.path.exists(p):
                    print(f"Trying to link: {p}")                    
                    for f in os.listdir(p):
                        src = f"{p}/{f}"
                        dst = f"{run_dir}/{f}"
                        if not os.path.exists(dst):
                            os.symlink(src, dst)
        
            # Modify namelist
            namelist = f"{run_dir}/OPTIONS.nam"
            with open(namelist, 'r') as f:
                content = f.read()
            content = re.sub(r'(NYEAR\s*=\s*)[0-9]+', lambda m: m.group(1) + str(year_start), content)
            content = re.sub(r'(NMONTH\s*=\s*)[0-9]+', lambda m: m.group(1) + str(month_start), content)
            content = re.sub(r'(NDAY\s*=\s*)[0-9]+', lambda m: m.group(1) + str(day_start), content)
            content = re.sub(r'(XTIME\s*=\s*)[0-9.]+', lambda m: m.group(1) + str(seconds_since_midnight) + '.', content)
            content = re.sub(r"CFORCING_FILETYPE\s*=\s*'.*'", f"CFORCING_FILETYPE = '{forcing_format}'", content)
            with open(namelist, 'w') as f:
                f.write(content)

            if init_to_namelist:
                print(f"Applying soil initialization to namelist for {expname}")
                subprocess.run([
                    'python3', f"{os.environ['OSVAS']}/scripts/python_scripts/apply_soil_initialization.py",
                    os.environ['STATION_NAME'], os.environ['OSVAS'], 'namelist'
                ], check=True)

            surfex_steps = [s.upper() for s in config['OSVAS_steps']['Surfex_steps']]
            os.chdir(run_dir)
            for step in surfex_steps:
                step_binary = resolve_surfex_executable(surfex_exe, step)
                print(f"Running {step} for {expname}: {step_binary}")
                subprocess.run([step_binary], check=True)
                if step == 'PREP' and init_to_prep:
                    print(f"Applying soil initialization to PREP files for {expname}")
                    subprocess.run([
                        'python3', f"{os.environ['OSVAS']}/scripts/python_scripts/apply_soil_initialization.py",
                        os.environ['STATION_NAME'], os.environ['OSVAS'], 'prep'
                    ], check=True)

            for f in os.listdir(run_dir):
                if f.startswith('SURFOUT') or f.endswith('OUT.nc') or f.startswith('LISTI') or f.startswith('Param'):
                    shutil.move(f"{run_dir}/{f}", f"{out_dir}/{f}")
            for f in os.listdir(run_dir):
                if f in ['PGD.nc', 'PREP.nc', 'OPTIONS.nam']:
                    shutil.move(f"{run_dir}/{f}", f"{out_dir}/{f}")
            expname_dt = round(time.time() - expname_st, 1)
            step3_timings.append((station_name, expname, expname_dt))
            print(f"⏱  Step 3 for {expname} ({station_name}) completed in {expname_dt}s")

            os.environ.clear()
            os.environ.update(surfex_base_environment)

    else:
        print("⏩ Skipping Step 3: Run SURFEX")

    # Step 4: Extract model SQLites
    if extract_model_sqlites:
        print("▶ Running Step 4: Extract model SQLITEs")
        sid = config['Station_metadata']['SID']
        common_fctable = config.get('Validation_data', {}).get('common_fctable', False)
        for expname in expnames:
            cmd = [
                'python3', 'nc2sqlite.py',
                '-p', 'param_dict.json',
                '-sl', '../../sqlites/station_list_SURFEX.csv',
                '-st', str(sid),
                '-o', f"{os.environ['OSVAS']}/sqlites/FCTABLES/{os.environ['STATION_NAME']}/",
                '-m', expname,
                f"{os.environ['OSVAS']}/RUNS/{os.environ['STATION_NAME']}/{expname}/output/"
            ]
            if common_fctable:
                cmd.insert(-1, '--common_fctable')
            subprocess.run(cmd, cwd=f"{os.environ['OSVAS']}/scripts/nc2sqlite/", check=True)
        osvas_root = Path(os.environ['OSVAS'])
        default_station_list = osvas_root / 'sqlites' / 'station_list_SURFEX.csv'
        for external_exp in external_expnames:
            def resolve_external_path(value):
                path = Path(value).expanduser()
                return path if path.is_absolute() else osvas_root / path

            station_list = resolve_external_path(
                external_exp.get('station_list', default_station_list)
            )
            param_list = str(resolve_external_path(external_exp['param_list']))
            input_path = str(resolve_external_path(external_exp['path']))
            if 'gribfilename_wildcards' in external_exp:
                grib_pattern = os.path.join(input_path, external_exp['gribfilename_wildcards'])
                output_path = os.path.join(
                    os.environ['OSVAS'], 'sqlites', 'FCTABLES',
                    'common_fctables' if common_fctable else os.environ['STATION_NAME']
                )
                cmd = [
                    'python3', '-m', 'grib2sqlite',
                    '-p', param_list,
                    '-s', str(station_list),
                    '-o', output_path,
                    '-m', external_exp['name'],
                    '-d', str(external_exp.get('debug_level', 2)),
                    grib_pattern
                ]
            else:
                cmd = [
                    'python3', 'nc2sqlite.py',
                    '-p', param_list,
                    '-sl', str(station_list),
                    '-o', f"{os.environ['OSVAS']}/sqlites/FCTABLES/{os.environ['STATION_NAME']}/",
                    '-m', external_exp['name'],
                ]
                if external_exp.get('filename_wildcards'):
                    cmd.extend(['--filename_wildcards', external_exp['filename_wildcards']])
                cmd.append(input_path)
                if common_fctable:
                    cmd.insert(-1, '--common_fctable')
            subprocess.run(cmd, cwd=f"{os.environ['OSVAS']}/scripts/nc2sqlite/", check=True)
    else:
        print("⏩ Skipping Step 4: Extract model SQLITEs")

    # Step 5: HARP verification
    if run_harp:
        print("▶ Running Step 5: HARP verification")
        harp_config_template = f"{os.environ['OSVAS']}/config_files/HARP/yaml_files/OSVAS_HARP_verif_template.yml"
        harp_config = f"{os.environ['OSVAS']}/config_files/HARP/yaml_files/OSVAS_HARP_verif_{os.environ['STATION_NAME']}.yml"
        shutil.copy(harp_config_template, harp_config)
        
        with open(harp_config, 'r') as f:
            harp_yaml = yaml.safe_load(f)
        
        harp_yaml['verif']['project_name'] = [f"OSVAS_{os.environ['STATION_NAME']}"]
        harp_yaml['verif']['fcst_model'] = expnames + [exp['name'] for exp in external_expnames]
        common_fctable = config['Validation_data'].get('common_fctable', False)
        fctable_path = 'common_fctables' if common_fctable else os.environ['STATION_NAME']
        harp_yaml['verif']['fcst_path'] = [f"{os.environ['OSVAS']}/sqlites/FCTABLES/{fctable_path}/"]
        common_obstable = config['Validation_data'].get('common_obstable', False)
        obstable_path = 'common_obstables' if common_obstable else os.environ['STATION_NAME']
        harp_yaml['verif']['obs_path'] = [f"{os.environ['OSVAS']}/sqlites/OBSTABLES/validation_data/{obstable_path}/"]
        harp_yaml['verif']['verif_path'] = [f"{os.environ['OSVAS']}/HARPVERIF/"]
        harp_yaml['post']['plot_output'] = [f"{os.environ['OSVAS']}/HARPVERIF/"]
        
        with open(harp_config, 'w') as f:
            yaml.dump(harp_yaml, f)
        
        os.makedirs(f"{os.environ['OSVAS']}/HARPVERIF/", exist_ok=True)
        
        validation_start = config['Validation_data']['validation_start']
        validation_end = config['Validation_data']['validation_end']
        start_dt = datetime.strptime(validation_start, '%Y-%m-%d %H:%M:%S')
        end_dt = datetime.strptime(validation_end, '%Y-%m-%d %H:%M:%S')
        start_date = f"{start_dt.year}{start_dt.month:02d}{start_dt.day:02d}"
        end_date = f"{end_dt.year}{end_dt.month:02d}{end_dt.day:02d}"
        
        vars_list = []
        for key in config['Validation_data']:
            if key.startswith('dataset'):
                vars_list.extend(config['Validation_data'][key]['variables'].keys())
        # Expand SWC_* and TS_* patterns to SWCi_1..14 and TSi_1..14
        expanded = []
        swc_added = False
        ts_added = False
        for var in vars_list:
            if re.fullmatch(r'SWC_[\d*]+', var) or var == 'SWC_*':
                if not swc_added:
                    expanded.extend([f'SWCi_{n}' for n in range(1, 15)])
                    swc_added = True
            elif re.fullmatch(r'TS_[\d*]+', var) or var == 'TS_*':
                if not ts_added:
                    expanded.extend([f'TSi_{n}' for n in range(1, 15)])
                    ts_added = True
            else:
                expanded.append(var)

        vars_str = ','.join(expanded)
        
        # Create a temporary .here marker in HARPSCRIPTS to ensure R's here package
        # resolves paths relative to HARPSCRIPTS, not to a parent OSVAS directory
        harpscripts_here_marker = os.path.join(os.environ['HARPSCRIPTS'], '.here')
        here_marker_created = False
        if not os.path.exists(harpscripts_here_marker):
            Path(harpscripts_here_marker).touch()
            here_marker_created = True
        
        try:
            subprocess.run([
                'Rscript', f"{os.environ['HARPSCRIPTS']}/verification/point_verif.R",
                '-start_date', start_date,
                '-end_date', end_date,
                '-config_file', harp_config,
                '-params_file', f"{os.environ['OSVAS']}/config_files/HARP/set_params.R",
                '-params_list', vars_str
            ], cwd=os.environ['HARPSCRIPTS'], check=True)
        finally:
            # Clean up the temporary .here marker if we created it
            if here_marker_created and os.path.exists(harpscripts_here_marker):
                os.remove(harpscripts_here_marker)
    else:
        print("⏩ Skipping Step 5: HARP verification")

    # Step 6: Display HARP results
    if display_harp:
        print("▶ Running Step 6: Display HARP verification")
        verif_path = f"{os.environ['OSVAS']}/HARPVERIF/"

        print("🚀 Checking HARP visualization apps...")

        # Check port availability
        dynamic_port_available = is_port_available(9999)
        vis_port_available = is_port_available(9998)

        if not dynamic_port_available and not vis_port_available:
            print("✅ Both apps are already running!")
            print(f"   📊 Dynamic app: http://localhost:9999/")
            print(f"   📈 Static visualization: http://localhost:9998/")
            print("   💡 On ATOS: Use SSH port forwarding to access from your local machine:")
            print("      ssh -L 9999:localhost:9999 -L 9998:localhost:9998 user@atos-host")
            print("💡 If you can't access them, try refreshing your browser or check if they're responding.")
        elif not dynamic_port_available:
            print("⚠️  Dynamic app is already running on port 9999")
            print(f"   📊 Access at: http://localhost:9999/")
            print("   💡 On ATOS: Use SSH port forwarding: ssh -L 9999:localhost:9999 user@atos-host")
            if vis_port_available:
                print("🚀 Launching static visualization app on port 9998...")
                subprocess.Popen([
                    'Rscript', 'launch_visapp_atos.R', '-img_dir', verif_path, '-port', '9998'
                ], cwd=f"{os.environ['HARPSCRIPTS']}/visualization/", stdout=open(f"{os.environ['OSVAS']}/visapp.log", 'w'), stderr=subprocess.STDOUT)
                print("✅ Static visualization app launched!")
                print(f"   📈 Access at: http://localhost:9998/")
                print("   💡 On ATOS: Use SSH port forwarding: ssh -L 9998:localhost:9998 user@atos-host")
        elif not vis_port_available:
            print("⚠️  Static visualization app is already running on port 9998")
            print(f"   📈 Access at: http://localhost:9998/")
            print("   💡 On ATOS: Use SSH port forwarding: ssh -L 9998:localhost:9998 user@atos-host")
            if dynamic_port_available:
                print("🚀 Launching dynamic app on port 9999...")
                subprocess.Popen([
                    'Rscript', 'launch_dynamicapp_atos.R', verif_path, '9999'
                ], cwd=f"{os.environ['HARPSCRIPTS']}/visualization/", stdout=open(f"{os.environ['OSVAS']}/dynamicapp.log", 'w'), stderr=subprocess.STDOUT)
                print("✅ Dynamic app launched!")
                print(f"   📊 Access at: http://localhost:9999/")
                print("   💡 On ATOS: Use SSH port forwarding: ssh -L 9999:localhost:9999 user@atos-host")
        else:
            print("🚀 Launching HARP visualization apps...")
            print(f"   📊 Dynamic app will be available at: http://localhost:9999/")
            print(f"   📈 Static visualization will be available at: http://localhost:9998/")
            print(f"   📝 Check logs at: {os.environ['OSVAS']}/dynamicapp.log and {os.environ['OSVAS']}/visapp.log")
            print("   💡 On ATOS: Use SSH port forwarding to access from your local machine:")
            print("      ssh -L 9999:localhost:9999 -L 9998:localhost:9998 user@atos-host")

            # Launch apps in background
            subprocess.Popen([
                'Rscript', 'launch_dynamicapp_atos.R', verif_path, '9999'
            ], cwd=f"{os.environ['HARPSCRIPTS']}/visualization/", stdout=open(f"{os.environ['OSVAS']}/dynamicapp.log", 'w'), stderr=subprocess.STDOUT)

            subprocess.Popen([
                'Rscript', 'launch_visapp_atos.R', '-img_dir', verif_path, '-port', '9998'
            ], cwd=f"{os.environ['HARPSCRIPTS']}/visualization/", stdout=open(f"{os.environ['OSVAS']}/visapp.log", 'w'), stderr=subprocess.STDOUT)

            print("✅ Apps launched! They may take a few seconds to start up.")
            print("💡 If apps don't start, check the log files for errors.")

        print(f"   📂 Verification files located at: {verif_path}")
    else:
        print("⏩ Skipping Step 6: Display HARP")

    print(f"OSVAS workflow on ATOS completed for {station_name}.")

print("All stations processed on ATOS.")
# Print a summary of how long Step 3 (Run SURFEX) took for every
# station/expname combination that was actually run
if step3_timings:
    print(f"\n{'='*60}")
    print("Step 3 (Run SURFEX) timing summary")
    print(f"{'='*60}")
    name_width = max(len(f"{s}/{e}") for s, e, _ in step3_timings)
    total_dt = 0.0
    for station_name, expname, dt in step3_timings:
        label = f"{station_name}/{expname}"
        print(f"  {label.ljust(name_width)}  {dt:>8.1f}s")
        total_dt += dt
    print(f"{'-'*60}")
    print(f"  {'TOTAL'.ljust(name_width)}  {total_dt:>8.1f}s")
    print(f"{'='*60}")
