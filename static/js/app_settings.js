// The app's Video settings screen (the owner only): every server-wide
// setting, built from /api/owner/video-settings so a setting added in
// app/core/settings.py appears here
// with no change to this file -- only its label in language.yaml.
//
// Edits collect into one set of changes and go to the server together on
// Save. "Reset" sends null for a field, which puts it back to the default
// from config.yaml / tunables.py. The Google client secret is never sent
// back; leaving its box empty keeps the stored one.
const AppSettings = {
  me: null,
  data: null,
  changes: {},
  loading: false,

  init( me ) {
    this.me = me;
    if ( !me.is_owner ) return;
    Dom.show( Dom.get( "app-settings-panel" ) , true );
    // Loaded the first time the screen is shown, and again on each return
    // unless there are unsaved edits.
    const whenShown = function () { if ( Nav.current() === "app-settings" ) AppSettings.open(); };
    window.addEventListener( "nav" , whenShown );
    whenShown();
    Dom.get( "app-settings-form" ).addEventListener( "submit" , this.onSave.bind( this ) );
    Dom.get( "app-settings-discard" ).addEventListener( "click" , this.discard.bind( this ) );
  },

  async open() {
    if ( this.loading || ( this.data && Object.keys( this.changes ).length ) ) return;
    this.loading = true;
    try {
      this.data = await Api.getAppSettings();
      this.changes = {};
      this.render();
    } catch ( error ) {
      App.showError( error.message );
    } finally {
      this.loading = false;
    }
  },

  text( key , values ) {
    return values ? I18n.format( key , values ) : I18n.get( key );
  },

  // How a value reads in "Default: …".
  shown( field , value ) {
    if ( field.type === "bool" ) return I18n.get( value ? "app_settings.value_on" : "app_settings.value_off" );
    if ( field.type === "cores" ) return value ? String( value ) : I18n.get( "app_settings.cores_default" );
    if ( value === "" || value == null ) return "—";
    return String( value );
  },

  render() {
    const root = Dom.get( "app-settings-groups" );
    Dom.clear( root );
    this.data.groups.forEach( function ( group ) {
      const card = Dom.el( "div" , { class: "card-body" , children: [
        Dom.el( "h2" , { class: "h5 card-title" , text: I18n.get( "app_settings.groups." + group.id ) } ),
      ] } );
      if ( group.id === "google" ) AppSettings.googleIntro( card );
      if ( group.id === "processing" ) AppSettings.machineIntro( card );
      group.fields.forEach( function ( field ) { card.appendChild( AppSettings.row( field ) ); } );
      root.appendChild( Dom.el( "section" , { class: "card settings-group" , children: [ card ] } ) );
    } );
    this.updateBar();
  },

  machineIntro( card ) {
    const machine = this.data.machine;
    if ( !machine ) return;
    const key = machine.physical && machine.physical !== machine.cores ? "app_settings.machine_physical" : "app_settings.machine";
    card.appendChild( Dom.el( "p" , { class: "small text-body-secondary" , text: I18n.format( key , machine ) } ) );
  },

  // A core count for the slider's readout; 0 (stored) is "no limit".
  coresText( count , total ) {
    if ( !count || count >= total ) return I18n.format( "app_settings.cores_all" , { total: total } );
    return I18n.format( "app_settings.cores_value" , { count: count , total: total } );
  },

  googleIntro( card ) {
    card.appendChild( Dom.el( "p" , { class: "small text-body-secondary" , text: I18n.get( "app_settings.google_steps" ) } ) );
    const code = Dom.el( "code" , { text: this.data.google_redirect_effective } );
    card.appendChild( Dom.el( "div" , { class: "redirect-box" , children: [
      Dom.el( "span" , { class: "small" , text: I18n.get( "app_settings.redirect_hint" ) } ),
      Dom.el( "span" , { class: "copy-line" , children: [
        code,
        Dom.el( "button" , {
          class: "btn btn-sm btn-outline-secondary",
          text: I18n.get( "google.copy_button" ) || I18n.get( "api_keys.copy_button" ),
          attrs: { type: "button" },
          on: { click: function () { Dom.copy( code ); } },
        } ),
      ] } ),
    ] } ) );
  },

  input( field , id ) {
    if ( field.type === "bool" ) {
      const box = Dom.el( "input" , { class: "form-check-input" , attrs: { type: "checkbox" , id: id } } );
      box.checked = Boolean( field.value );
      box.addEventListener( "change" , function () { AppSettings.set( field , box.checked ); } );
      return box;
    }
    if ( field.type === "choice" ) {
      const select = Dom.el( "select" , { class: "form-select" , attrs: { id: id } , children: field.choices.map( function ( choice ) {
        return Dom.el( "option" , { text: String( choice ) , attrs: { value: String( choice ) } } );
      } ) } );
      select.value = String( field.value );
      select.addEventListener( "change" , function () { AppSettings.set( field , Number( select.value ) ); } );
      return select;
    }
    if ( field.type === "cores" ) {
      // The right end means no limit, stored as 0.
      const total = field.max;
      const slider = Dom.el( "input" , { class: "cores-slider" , attrs: {
        type: "range" , id: id , min: "1" , max: String( total ) , step: "1" ,
      } } );
      slider.value = String( field.value && field.value < total ? field.value : total );
      const readout = Dom.el( "output" , { class: "small" , attrs: { for: id } } );
      const show = function () {
        const count = Number( slider.value );
        Dom.text( readout , AppSettings.coresText( count , total ) );
        slider.setAttribute( "aria-valuetext" , readout.textContent );
      };
      show();
      slider.addEventListener( "input" , function () {
        show();
        const count = Number( slider.value );
        AppSettings.set( field , count >= total ? 0 : count );
      } );
      return Dom.el( "div" , { class: "cores-input" , children: [ slider , readout ] } );
    }
    if ( field.type === "str" || field.type === "secret" ) {
      const attrs = { type: field.type === "secret" ? "password" : "text" , id: id , spellcheck: "false" };
      if ( field.type === "secret" ) {
        attrs.placeholder = I18n.get( field.set ? "app_settings.secret_set" : "app_settings.secret_unset" );
        attrs.autocomplete = "new-password";
      } else if ( field.key === "google_redirect_url" ) {
        attrs.placeholder = this.data.google_redirect_default;
      }
      const box = Dom.el( "input" , { class: "form-control" , attrs: attrs } );
      box.value = field.type === "secret" ? "" : String( field.value || "" );
      if ( field.key === "google_redirect_url" && field.value === this.data.google_redirect_default && !field.overridden ) box.value = "";
      box.addEventListener( "input" , function () { AppSettings.set( field , box.value ); } );
      return box;
    }
    const attrs = { type: "number" , id: id , inputmode: field.type === "int" ? "numeric" : "decimal" };
    if ( field.min != null ) attrs.min = String( field.min );
    if ( field.max != null ) attrs.max = String( field.max );
    if ( field.step != null ) attrs.step = String( field.step );
    const box = Dom.el( "input" , { class: "form-control" , attrs: attrs } );
    box.value = String( field.value );
    box.addEventListener( "input" , function () {
      AppSettings.set( field , box.value === "" ? undefined : Number( box.value ) );
    } );
    return box;
  },

  row( field ) {
    const id = "setting-" + field.key;
    const label = I18n.get( "app_settings.fields." + field.key + ".label" ) || field.key;
    const help = I18n.get( "app_settings.fields." + field.key + ".help" );
    const reset = Dom.el( "button" , {
      class: "btn btn-sm btn-outline-secondary",
      text: I18n.get( "app_settings.reset_button" ),
      attrs: { type: "button" },
      on: { click: function () { AppSettings.reset( field , row ); } },
    } );
    reset.hidden = !field.overridden;
    const meta = Dom.el( "span" , { class: "small text-body-secondary" , text: field.type === "secret" ? "" :
      I18n.format( "app_settings.default_label" , { value: AppSettings.shown( field , field.default ) } ) } );
    const changed = Dom.el( "span" , { class: "badge text-bg-secondary setting-changed" , text: I18n.get( "app_settings.changed_label" ) } );
    changed.hidden = !field.overridden;
    const row = Dom.el( "div" , { class: "setting-row" + ( field.type === "bool" ? " is-bool" : "" ) , children: [
      Dom.el( "div" , { class: "setting-text" , children: [
        Dom.el( "label" , { text: label , attrs: { for: id } } ),
        help ? Dom.el( "p" , { class: "small text-body-secondary" , text: help } ) : null,
        Dom.el( "div" , { class: "setting-meta" , children: [ meta , changed , reset ] } ),
      ].filter( Boolean ) } ),
      Dom.el( "div" , { class: "setting-input" , children: [ this.input( field , id ) ] } ),
    ] } );
    row.setAttribute( "data-key" , field.key );
    return row;
  },

  set( field , value ) {
    if ( value === undefined ) {
      delete this.changes[ field.key ];
    } else if ( field.type !== "secret" && value === field.value && !( field.key in this.changes && this.changes[ field.key ] === null ) ) {
      delete this.changes[ field.key ];
    } else if ( field.type === "secret" && value === "" ) {
      delete this.changes[ field.key ];
    } else {
      this.changes[ field.key ] = value;
    }
    this.markRow( field.key );
    this.updateBar();
  },

  reset( field , row ) {
    this.changes[ field.key ] = null;
    const box = row.querySelector( "input, select" );
    if ( field.type === "cores" ) {
      box.value = String( field.default && field.default < field.max ? field.default : field.max );
      box.dispatchEvent( new Event( "input" ) );
      this.changes[ field.key ] = null;
    } else if ( field.type === "bool" ) box.checked = Boolean( field.default );
    else if ( field.type === "secret" || field.key === "google_redirect_url" ) box.value = "";
    else box.value = String( field.default );
    this.markRow( field.key );
    this.updateBar();
  },

  markRow( key ) {
    const row = Dom.get( "app-settings-groups" ).querySelector( '[data-key="' + key + '"]' );
    if ( row ) row.classList.toggle( "is-dirty" , key in this.changes );
  },

  updateBar() {
    const dirty = Object.keys( this.changes ).length > 0;
    Dom.get( "app-settings-save" ).disabled = !dirty;
    Dom.get( "app-settings-discard" ).disabled = !dirty;
    Dom.text( Dom.get( "app-settings-status" ) , dirty ? I18n.get( "app_settings.unsaved_notice" ) : "" );
  },

  discard() {
    this.changes = {};
    this.render();
  },

  async onSave( event ) {
    event.preventDefault();
    const button = Dom.get( "app-settings-save" );
    button.disabled = true;
    try {
      const changes = this.changes;
      const before = this.previousValues( changes );
      await this.applySaved( changes );
      Dom.text( Dom.get( "app-settings-status" ) , I18n.get( "app_settings.saved_notice" ) );
      Undo.saved( event.target );
      Undo.record( {
        label: I18n.get( "undo.settings" ),
        toast: true,
        undo: function () { return AppSettings.applySaved( before ); },
        redo: function () { return AppSettings.applySaved( changes ); },
      } );
    } catch ( error ) {
      App.showError( error.message );
      this.updateBar();
    }
  },

  async applySaved( changes ) {
    this.data = await Api.saveAppSettings( changes );
    this.changes = {};
    this.render();
    this.afterSave();
  },

  // What to send to put these settings back: the value it had, or null for one
  // that was at its default. A secret is never here to send, so an undo leaves
  // it alone -- the page does not have the old one.
  previousValues( changes ) {
    const before = {};
    this.data.groups.forEach( function ( group ) {
      group.fields.forEach( function ( field ) {
        if ( !( field.key in changes ) || field.type === "secret" ) return;
        before[ field.key ] = field.overridden ? field.value : null;
      } );
    } );
    return before;
  },

  // Settings that change what the rest of the page offers.
  afterSave() {
    const field = function ( key ) {
      for ( const group of AppSettings.data.groups ) {
        for ( const entry of group.fields ) if ( entry.key === key ) return entry;
      }
      return null;
    };
    const youtube = field( "youtube_enabled" );
    if ( youtube ) {
      Dom.show( Dom.get( "youtube-form" ) , youtube.value );
      Dom.show( Dom.get( "youtube-hint" ) , youtube.value && I18n.get( "convert.youtube_hint" ) !== "" );
    }
    Google.refresh();
  },
};
